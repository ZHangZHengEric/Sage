"""Checkpointable single-Agent model/tool execution loop.

The Loop owns Step orchestration, not durable storage or provider behavior. It
asks Context, Model, Tool, and Policy ports for decisions and records every
observable lifecycle change through `RuntimePort`/`SessionStore`.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
from datetime import timedelta, datetime, timezone
from dataclasses import dataclass
from collections.abc import Callable, AsyncGenerator, Awaitable
from contextlib import nullcontext
from contextvars import ContextVar
from functools import partial
from typing import cast

from sagents.v2.runtime.execution.ownership import (
    can_defer_run,
    is_lease_loss,
    model_retry_wait_scope,
    require_execution_ownership,
)
from sagents.v2.runtime.framework_phases import measure_framework_phase
from sagents.v2.contracts.conversation import order_tool_context
from sagents.v2.agent.observed import current_agent_observation, observe_preparation, observe_state_commit
from sagents.v2.runtime.framework_phases import measure_framework_phase
from sagents.v2.agent.progress import inspection_progress, repeated_cycles, tool_cycle_fingerprint
from sagents.v2.agent.checkpoint_history import CheckpointHistory
from sagents.v2.agent.state import AgentLoopCheckpointCodec, AgentLoopCheckpointState
from sagents.v2.agent.stream_batcher import StreamEventBatcher
from sagents.v2.agent.model_recovery import (
    can_repair_model_arguments,
    argument_recovery_guidance,
)
from sagents.v2.model.contracts import (
    ModelEventKind,
    ModelStreamEvent,
    ModelMessage,
    ModelResponse,
    ModelToolCall,
)
from sagents.v2.model.delivery_text import clean_delivery_text
from sagents.v2.contracts.model_recovery import ModelRecoveryAction, ModelRecoveryState, ModelFailure, ModelFailureKind
from sagents.v2.model.recovery_policy import (
    ModelRecoveryPolicy, checked_response, reserve_recovery, failure_from_error,
)
from sagents.v2.agent.step_request import (
    AgentStepRequestBuilder,
    DefaultAgentStepRequestBuilder,
    media_capabilities,
    tools_for_invocation_mode,
    tools_for_model_inputs,
)
from sagents.v2.context import ContextAssembler, DefaultContextAssembler
from sagents.v2.context.system_context import with_session_context
from sagents.v2.context.summary import reuse_summary_validation
from sagents.v2.context.session_history import (
    RunLedgerRebuilder,
    SessionEventModelProjector,
    SessionHistoryLedgerBuilder,
)
from sagents.v2.memory import (
    DirectMemoryRecallQueryGenerator,
    MemoryRecallQueryGenerator,
)
from sagents.v2.model.provider import ModelProvider
from sagents.v2.model.inline_images import reuse_inline_image_checks
from sagents.v2.agent.policy.plugins.continuation import CompositeContinuationPolicy
from sagents.v2.agent.policy.continuation import (
    ContinuationAction,
    ContinuationContext,
    ContinuationPolicy,
    ContinuationSignalProvider,
    ContinuationSignals,
    ContinuationDecision,
    InteractionDraft,
)
from sagents.v2.agent.policy.approval_memory import (
    REMEMBER_DECISION,
    ApprovalMemory,
    RememberedApproval,
    ApprovalScope,
)
from sagents.v2.agent.policy.plugins.tool_policy import DefaultToolPolicy
from sagents.v2.agent.policy.tool_policy import ToolPolicyAction, ToolPolicyContext, ToolPolicyDecision
from sagents.v2.tool.contracts import (
    CancelSemantics,
    ReconcileResult,
    ReconcileState,
    ResumeStrategy,
    SideEffectLevel,
    ToolCall,
    ToolCancellationState,
    ToolCancellationResult,
    ToolDefinition,
    ToolExecutionResult,
)
from sagents.v2.tool.arguments import apply_system_context_overrides
from sagents.v2.tool.provider import ToolCatalog, ToolExecutor
from sagents.v2.tool.plugins.selection_recent import RecentToolSelectionPolicy
from sagents.v2.tool.selection import (
    ToolSelectionPolicy,
    ToolSelectionPrepareContext,
)
from sagents.v2.contracts.checkpoint import (
    Checkpoint,
    Suspension,
    SuspensionReason,
)
from sagents.v2.contracts.common import new_id, utc_now
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
    error_diagnostic_message,
    exception_diagnostic_message,
)
from sagents.v2.contracts.events import (
    CheckpointEventData,
    ContinuationEventData,
    ItemEventData,
    InteractionEventData,
    SkillStateEventData,
    PolicyEventData,
    RunEventData,
    StepEventData,
    ToolEventData,
    TurnEventData,
    UsageEventData,
    EventSource,
    EventSourceType,
)
from sagents.v2.contracts.interactions import (
    BlockingScope,
    InteractionRequest,
    InteractionType,
)
from sagents.v2.contracts.items import (
    AudioBlock,
    FileBlock,
    ImageBlock,
    ItemSnapshot,
    ItemStatus,
    JsonBlock,
    MessageItemData,
    ReasoningItemData,
    TextBlock,
    ToolCallItemData,
    ToolResultItemData,
    UsageSummary,
    Visibility,
)
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import (
    RunSnapshot,
    RunState,
    TERMINAL_RUN_STATES,
)
from sagents.v2.contracts.commands import CancelRun, InputItem, StartRun
from sagents.v2.runtime.contracts import RuntimePort
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.prompt_i18n import run_prompt_language
from sagents.v2.i18n import (
    error_recovery_payload,
    localize_error,
    normalize_language,
    recovery_payload,
    tr,
)


from sagents.v2.tool.result_processing import ToolResultProcessor


class _SkillInitializationPaused(Exception):
    """A completed preload is a safe boundary for a requested pause."""


@dataclass(frozen=True)
class _DriveIteration:
    run: RunSnapshot
    state: AgentLoopCheckpointState
    empty_response_retries: int
    context_overflow_retries: int
    stop: bool = False
    ledger_digest: str | None = None


class _LedgerDigest:
    """Extend the canonical checkpoint hash as the active ledger grows."""

    def __init__(self) -> None:
        self.messages: tuple[ModelMessage, ...] = ()
        self.prefix = hashlib.sha256(b"[")
        self.previous_prefix = self.prefix.copy()
        self.previous_count = 0

    def calculate(self, messages: tuple[ModelMessage, ...]) -> str:
        offset = len(self.messages)
        prefix = self.prefix
        if messages is not self.messages:
            common = next(
                (index for index, (previous, current) in enumerate(zip(self.messages, messages))
                 if previous is not current),
                min(offset, len(messages)),
            )
            if common < offset:
                # Model completion may rebuild the assistant message before
                # appending tool results. The prior committed prefix still fits.
                if common >= self.previous_count:
                    prefix = self.previous_prefix
                    offset = self.previous_count
                else:
                    prefix = hashlib.sha256(b"[")
                    offset = 0
        if offset < len(messages):
            # Keep the persisted JSON and hash format byte-for-byte compatible.
            extended = prefix.copy()
            encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            exclude = {"metadata": {"source_session_id", "source_run_id", "source_item_id"}}
            for index in range(offset, len(messages)):
                if index:
                    extended.update(b",")
                extended.update(encoder.encode(messages[index].model_dump(mode="json", exclude=exclude)).encode())
            self.previous_prefix = prefix
            self.previous_count = offset
            prefix = extended
        elif offset < self.previous_count:
            self.previous_prefix = prefix
            self.previous_count = offset
        self.prefix = prefix
        self.messages = messages
        digest = prefix.copy()
        digest.update(b"]")
        return f"sha256:{digest.hexdigest()}"


_ACTIVE_LEDGER_DIGEST: ContextVar[_LedgerDigest | None] = ContextVar("agent_ledger_digest", default=None)


@dataclass
class _DriveReads:
    run_id: str
    store: object
    command: StartRun | None
    resolved_effects_through: int = 0
    # One already-built response, handed back to the same step after commit.
    response_checkpoint: tuple[ModelResponse, AgentLoopCheckpointState] | None = None


_ACTIVE_DRIVE_READS: ContextVar[_DriveReads | None] = ContextVar("agent_drive_reads", default=None)


async def _driving_command(store, run_id: str) -> StartRun:
    reads = _ACTIVE_DRIVE_READS.get()
    if (
        reads is not None
        and reads.store is store
        and reads.run_id == run_id
        and reads.command is not None
    ):
        return reads.command
    return await store.get_start_command(run_id)


class AgentLoopEngine:
    # Retry only the uncommitted model request, before Tool dispatch. Partial
    # Items are cancelled and never enter canonical model history.
    _PROVIDER_RETRY_BASE_SECONDS = 1.0
    _PROVIDER_RETRY_MAX_SECONDS = 60.0

    """Composable model/tool loop with durable, resumable side-effect barriers."""

    def __init__(
        self,
        *,
        runtime: RuntimePort,
        model: ModelProvider,
        tool_catalog: ToolCatalog,
        tool_executor: ToolExecutor,
        tool_result_processor: ToolResultProcessor | None = None,
        tool_result_runtime=None,
        tool_policy: DefaultToolPolicy | None = None,
        approval_memory: ApprovalMemory | None = None,
        tool_selection_policy: ToolSelectionPolicy | None = None,
        direct_tools: tuple[str, ...] = (),
        continuation_policy: ContinuationPolicy | None = None,
        continuation_signal_provider: ContinuationSignalProvider | None = None,
        context_assembler: ContextAssembler | None = None,
        step_request_builder: AgentStepRequestBuilder | None = None,
        ledger_rebuilder: RunLedgerRebuilder | None = None,
        automatic_memory_recall: bool = False,
        memory_recall_limit: int = 5,
        memory_recall_query_generator: MemoryRecallQueryGenerator | None = None,
        tool_selection_model: ModelProvider | None = None,
        delegated_run_controller=None,
        expected_resolved_spec_hash: str | None = None,
        self_configuration=None,
        skill_loader=None,
        preload_skills: tuple[str, ...] = (),
        stream_conversation_replies: bool = False,
        clock: Callable = utc_now,
    ) -> None:
        self.self_configuration = self_configuration
        self.stream_conversation_replies = stream_conversation_replies
        if self_configuration is not None:
            if step_request_builder is not None:
                raise ValueError(
                    "self configuration requires the standard step request builder"
                )
            from copy import copy

            # Hosts may reuse their base loader for child loops. Keep capability
            # additions private to this Agent rather than mutating that shared loader.
            skill_loader = copy(skill_loader) if skill_loader is not None else None
            tool_catalog, tool_executor = self_configuration.bind(
                tool_catalog, tool_executor, skill_loader
            )
            if context_assembler is None:
                context_assembler = DefaultContextAssembler(
                    history_reader=runtime.session_store
                )
            if not isinstance(context_assembler, DefaultContextAssembler):
                raise ValueError("self configuration requires DefaultContextAssembler")
            context_assembler = copy(context_assembler)
            from sagents.v2.skill.context import (
                AvailableSkillsContextProvider,
                ActiveSkillsContextProvider,
            )

            # Existing providers captured the pre-bind catalog. Replace those
            # references so a freshly registered Skill is discoverable immediately.
            skill_context = next(
                (provider for provider in context_assembler.providers
                 if isinstance(provider, AvailableSkillsContextProvider)),
                None,
            )
            providers = tuple(
                provider
                for provider in context_assembler.providers
                if not isinstance(
                    provider,
                    (AvailableSkillsContextProvider, ActiveSkillsContextProvider),
                )
            )
            assert skill_loader is not None
            context_assembler.providers = (
                *providers,
                AvailableSkillsContextProvider(
                    skill_loader.catalog,
                    default_visible_skills=skill_context.default_visible_skills
                    if skill_context is not None else None,
                    search_enabled=skill_context is not None and skill_context.search_enabled,
                    load_by_reference=getattr(skill_loader, "run_provider", None) is not None,
                ),
                ActiveSkillsContextProvider(skill_loader),
                self_configuration,
            )
        self.skill_loader = skill_loader
        self.preload_skills = preload_skills
        self._checkpoint_skills = skill_loader is not None and (
            bool(preload_skills) or getattr(skill_loader, "run_provider", None) is not None
        )
        self._last_skill_states: dict[str, dict] = {}
        self.runtime = runtime
        self._checkpoint_history = CheckpointHistory(
            runtime.session_store,
            write_references=os.environ.get("SAGE_V2_CHECKPOINT_HISTORY_REFERENCES") == "1",
        )
        self.model = model
        self.tool_catalog = tool_catalog
        self.tool_executor = tool_executor
        self.tool_result_processor = tool_result_processor
        self.tool_result_runtime = tool_result_runtime
        self.tool_policy = tool_policy or DefaultToolPolicy()
        # 审批记忆：没有端口时 approve_and_remember 只等价于 approve_once。
        self.approval_memory = approval_memory
        self.tool_selection_policy = (
            tool_selection_policy or RecentToolSelectionPolicy()
        )
        self.tool_selection_model = tool_selection_model or model
        self._prepared_tool_selection_runs: set[str] = set()
        self.continuation_policy = continuation_policy or CompositeContinuationPolicy()
        self.continuation_signal_provider = continuation_signal_provider
        self.context_assembler = context_assembler or DefaultContextAssembler(
            history_reader=runtime.session_store
        )
        self._builtin_step_request_builder = step_request_builder is None
        self.step_request_builder = (
            step_request_builder
            or DefaultAgentStepRequestBuilder(
                context_assembler=self.context_assembler,
                tool_catalog=self.tool_catalog,
                tool_selection_policy=self.tool_selection_policy,
                direct_tools=direct_tools,
                context_budget=getattr(self.context_assembler, "budget", None),
                model=model,
            )
        )
        history = self.context_assembler.history if type(self.context_assembler) is DefaultContextAssembler else None
        if (
            ledger_rebuilder is None
            and history is not None
            and history.reader is runtime.session_store
            and type(history.projector) is SessionEventModelProjector
        ):
            ledger_rebuilder = history
        self.ledger_rebuilder = ledger_rebuilder or SessionHistoryLedgerBuilder(runtime.session_store)
        if history is not None and self.ledger_rebuilder is not history:
            history.storage_window = False
        self.automatic_memory_recall = automatic_memory_recall
        self.memory_recall_limit = max(1, min(int(memory_recall_limit), 100))
        self.memory_recall_query_generator = (
            memory_recall_query_generator or DirectMemoryRecallQueryGenerator()
        )
        self.delegated_run_controller = delegated_run_controller
        self.expected_resolved_spec_hash = expected_resolved_spec_hash
        self.clock = clock
        self._budget_usage_cache: dict[str, tuple[int, int]] = {}
        from sagents.v2.runtime.lifecycle import DurableRunLifecycle

        self.lifecycle = DurableRunLifecycle(runtime)

    async def execute(self, run_id: str, context: RequestContext) -> RunSnapshot:
        return await self.execute_coordinated(run_id, context)

    async def execute_coordinated(
        self, run_id: str, context: RequestContext, *,
        run: RunSnapshot | None = None, start_command: StartRun | None = None,
    ) -> RunSnapshot:
        """Start the first Turn for a newly accepted Run."""

        run = run if run is not None else await self.runtime.get_run(run_id)
        self._assert_resolved_spec_compatible(run.resolved_spec_hash)
        if run.state == RunState.QUEUED:
            run = await self.runtime.start_execution(
                run_id=run_id,
                expected_revision=run.revision,
                context=context,
                idempotency_key=f"loop-start:{run_id}",
            )
        if run.state != RunState.RUNNING:
            raise self._conflict(
                "loop.run_not_runnable", f"run is {run.state.value}, not running"
            )
        command = start_command if start_command is not None else await self.runtime.session_store.get_start_command(run_id)
        command = with_session_context(command, run.session_id)
        context = self._context_for_command(context, command)
        await self._prepare_self_configuration(run_id, context)
        await self._restore_skill_state(run_id)
        turn_id = new_id("turn")
        messages = await self.context_assembler.initial_ledger(
            command, run_id=run.run_id
        )
        get_storage_base = getattr(self.context_assembler, "storage_history_base", None)
        state = AgentLoopCheckpointState(
            turn_id=turn_id,
            step_number=1,
            messages=messages,
            storage_history_base=get_storage_base(run_id) if callable(get_storage_base) else None,
            pending_flow_boundary=command.config.flow_boundary,
        )
        run = await self._commit_running(
            run,
            context,
            (
                EventDraft(
                    type="turn.started",
                    turn_id=turn_id,
                    data=TurnEventData(state="started"),
                ),
            ),
            recovery_state=state,
        )
        try:
            run = await self._initialize_skills(run, command, context)
        except _SkillInitializationPaused:
            return await self._suspend_at_safe_point(
                await self.runtime.get_run(run.run_id), state, context
            )
        except Exception as exc:
            return await self._fail_skill_initialization(run, state, command, exc, context)
        from sagents.v2.model.recovery_scope import recovery_scope
        from sagents.v2.runtime.artifact.workspace_images import bind_image_workspace
        scope = await self._create_recovery_scope(run, state, command, context)
        with recovery_scope(scope), bind_image_workspace(self.tool_result_runtime):
            tool_selection_task = asyncio.create_task(
                self._prepare_tool_selection(
                    command=command,
                    run_id=run_id,
                    messages=messages,
                    language=context.language,
                )
            )
            try:
                if self.automatic_memory_recall:
                    run, state = await self._run_automatic_memory_recall(
                        run, state, command, context, tool_selection_task
                    )
                else:
                    await tool_selection_task
                    run = await self.runtime.get_run(run.run_id)
            except BaseException as exc:
                if not tool_selection_task.done():
                    tool_selection_task.cancel()
                await asyncio.gather(tool_selection_task, return_exceptions=True)
                if isinstance(exc, Exception):
                    error = (
                        exc.info
                        if isinstance(exc, SageV2Error)
                        else RuntimeErrorInfo(
                            code="loop.preparation_failed",
                            category=ErrorCategory.PROVIDER_PERMANENT,
                            message=exception_diagnostic_message(exc),
                            safe_to_resume=True,
                        )
                    )
                    if self._provider_retry_allowed(error, command, state) and (
                        not self.automatic_memory_recall
                        or (not tool_selection_task.cancelled() and tool_selection_task.exception() is exc)
                    ):
                        run, state = await self._schedule_provider_retry(
                            await self.runtime.get_run(run.run_id), state,
                            new_id("step_preparation"), error, command, context,
                        )
                        if can_defer_run(run.run_id, model_retry=True):
                            return run
                        return await self._drive(run, state, context)
                    return await self._fail(
                        run, state, new_id("step_preparation"), error, context
                    )
                raise
            return await self._drive(run, state, context)

    async def _restore_skill_state(self, run_id, *, checkpoint_state=None, legacy=False) -> None:
        if not self._checkpoint_skills or self.skill_loader is None:
            return
        snapshot = checkpoint_state
        if snapshot is None:
            events = await self.runtime.session_store.read_events(run_id)
            snapshot = next((event.data.state for event in reversed(events)
                             if event.type == "skill.state" and isinstance(event.data, SkillStateEventData)), None)
        if snapshot is None and legacy:
            # Old suspended Runs never acquire newly configured defaults.
            snapshot = await self.skill_loader.snapshot_run(run_id)
            snapshot.update(preloads_complete=True, history_initialized=True)
        if snapshot is not None:
            await self.skill_loader.restore_run(run_id, snapshot)
            self._last_skill_states[run_id] = snapshot

    async def _initialize_skills(self, run, command, context) -> RunSnapshot:
        with observe_preparation(run.run_id, "skill_preloads", "技能预加载结束", session_id=run.session_id) if self.preload_skills else nullcontext():
            if not self.preload_skills:
                return run
            if self.skill_loader is None:
                raise ValueError("preload_skills requires a skill loading provider")

            async def persist():
                nonlocal run
                current = await self.runtime.get_run(run.run_id)
                try:
                    run = await self._commit_running(
                        current, context, (),
                        expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED},
                    )
                except SageV2Error as exc:
                    # A pause can win CAS while the activation snapshot is read.
                    # Retry only the state commit, never the completed skill load.
                    if exc.info.code != "run.revision_conflict":
                        raise
                    current = await self.runtime.get_run(run.run_id)
                    if current.state != RunState.SUSPEND_REQUESTED:
                        raise
                    run = await self._commit_running(
                        current, context, (), expected_states={RunState.SUSPEND_REQUESTED}
                    )
                if run.state == RunState.SUSPEND_REQUESTED:
                    raise _SkillInitializationPaused()

            await self.skill_loader.initialize_preloads(
                self.preload_skills, run_id=run.run_id, on_progress=persist
            )
            return run

    async def _fail_skill_initialization(self, run, state, command, exc, context) -> RunSnapshot:
        cause = exc.info if isinstance(exc, SageV2Error) else None
        snapshot = (await self.skill_loader.snapshot_run(run.run_id)
                    if self.skill_loader is not None else {})
        pending = [name for name in self.preload_skills
                   if name not in snapshot.get("processed_preloads", ())]
        error = RuntimeErrorInfo(
            code="skill.preload_failed",
            category=cause.category if cause else ErrorCategory.PROVIDER_PERMANENT,
            message=(f"Skill initialization failed for Agent {command.agent_id!r}, "
                     f"Run {run.run_id!r}, skill {pending[0] if pending else None!r}: "
                     f"{cause.message if cause else exception_diagnostic_message(exc)}"),
            safe_to_resume=cause.safe_to_resume if cause else False,
            retryable=cause.retryable if cause else False,
            metadata={"agent_id": command.agent_id, "run_id": run.run_id,
                      "skill_name": pending[0] if pending else None,
                      "stage": "preload", "cause_code": cause.code if cause else None,
                      "cause": cause.model_dump(mode="json") if cause else None},
        )
        current = await self.runtime.get_run(run.run_id)
        step_id = new_id("step_preload")
        if current.state in TERMINAL_RUN_STATES or (
            current.state == RunState.RUNNING
            and not (error.safe_to_resume or error.retryable)
        ):
            return await self._fail(current, state, step_id, error, context)
        current = await self._commit_running(current, context, (EventDraft(
            type="step.failed", turn_id=state.turn_id, step_id=step_id,
            data=StepEventData(state="failed", error=error),
        ),), expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED})
        if current.state == RunState.SUSPEND_REQUESTED:
            return await self._suspend_at_safe_point(current, state, context)
        return await self._fail(current, state, step_id, error, context)

    async def _prepare_self_configuration(self, run_id, context) -> None:
        if self.self_configuration is not None:
            with observe_preparation(run_id, "self_configuration", "Agent 自配置准备结束"):
                changed = await self.self_configuration.prepare(run_id, context)
            if changed:
                self._prepared_tool_selection_runs.discard(run_id)

    async def _prepare_tool_selection(
        self, *, command, run_id: str, messages, language: str | None
    ) -> None:
        """Prepare once per Run in this engine, including reconstructed engines."""

        if run_id in self._prepared_tool_selection_runs:
            return

        with observe_preparation(
            run_id, "tool_selection", "工具目录与选择策略准备结束",
            aggregate_phase="tool_selection_prepare_wall",
        ):
            catalog_tools = await self.tool_catalog.list_tools(run_id=run_id)
            catalog_tools = tools_for_invocation_mode(
                catalog_tools, command.invocation_mode
            )
            catalog_tools = await tools_for_model_inputs(
                catalog_tools,
                self.model,
                command.config.model_bindings.get("primary", "primary"),
            )
            await self.tool_selection_policy.prepare(
                ToolSelectionPrepareContext(
                    run_id=run_id,
                    tools=catalog_tools,
                    messages=await self._windowed_ledger(command, run_id, messages),
                    language=normalize_language(language),
                    model=self.tool_selection_model,
                )
            )
        self._prepared_tool_selection_runs.add(run_id)

    async def _windowed_ledger(self, command, run_id, messages):
        window = getattr(self.context_assembler, "windowed_ledger", None)
        return await window(command, messages, run_id=run_id) if window else messages

    async def _run_automatic_memory_recall(
        self, run, state, command, context, tool_selection_task
    ) -> tuple[RunSnapshot, AgentLoopCheckpointState]:
        """Run v1-compatible Memory recall as a real Tool input/output pair."""

        latest_user = next(
            (item for item in reversed(command.input) if item.role == "user"), None
        )
        user_input = (
            "\n".join(
                block.text for block in latest_user.content if isinstance(block, TextBlock)
            ).strip()
            if latest_user is not None
            else ""
        )
        query = ""
        if user_input:
            generate = self.memory_recall_query_generator.generate
            # Third-party query generators using the original port remain compatible.
            query_options = {"run_id": run.run_id}
            if "language" in inspect.signature(generate).parameters:
                query_options["language"] = run_prompt_language(command.config.metadata)
            query = await generate(user_input, **query_options)
        # Both preparations may write model recovery events. Finish them before
        # taking the revision used to commit the memory tool call.
        await tool_selection_task
        run = await self.runtime.get_run(run.run_id)
        if not query.strip():
            return run, state
        try:
            definition = await self.tool_catalog.get_tool(
                "search_memory", run_id=run.run_id
            )
        except SageV2Error as exc:
            if exc.info.code == "tool.not_found":
                return run, state
            raise

        prepare_history_search = getattr(self.context_assembler, "prepare_history_search", None)
        if prepare_history_search is not None:
            await prepare_history_search(
                command, state.messages, run_id=run.run_id, session_id=run.session_id,
            )

        scope = command.config.metadata.get("memory_scope")
        configured_limit = scope.get("limit") if isinstance(scope, dict) else None
        limit = self.memory_recall_limit
        if configured_limit is not None:
            try:
                limit = max(1, min(int(configured_limit), 100))
            except (TypeError, ValueError):
                pass
        model_call = ModelToolCall(
            tool_call_id=new_id("call_memory_recall"),
            name="search_memory",
            arguments=apply_system_context_overrides(
                definition, {"query": query, "top_k": limit}, command.config.metadata
            ),
        )
        call = ToolCall(
            tool_call_id=model_call.tool_call_id,
            tool_name=model_call.name,
            arguments=model_call.arguments,
            operation_id=new_id("operation"),
            idempotency_key=f"{run.run_id}:automatic-memory-recall",
            owner_run_id=run.run_id,
            owner_agent_id=command.agent_id,
            owner_session_id=run.session_id,
        )
        step_id = new_id("step_memory_recall")
        item_id = new_id("item")
        item = self._item(
            item_id,
            run.run_id,
            state.turn_id,
            step_id,
            ToolCallItemData(
                tool_call_id=model_call.tool_call_id,
                tool_name=model_call.name,
                arguments=model_call.arguments,
            ),
        )
        run = await self._commit_running(
            run,
            context,
            (
                EventDraft(
                    type="step.started",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    data=StepEventData(state="started", attempt=1),
                ),
                EventDraft(
                    type="item.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    item_id=item_id,
                    data=ItemEventData(operation="completed", item=item),
                ),
            ),
        )
        assistant = ModelMessage(
            role="assistant",
            tool_calls=(model_call,),
        )
        state = state.model_copy(update={"messages": (*state.messages, assistant)})
        run, policy, _ = await self._authorize_tool_call(
            run, call, definition, context, state.turn_id, step_id, command.invocation_mode
        )
        if policy.action == ToolPolicyAction.ALLOW:
            run, result = await self._dispatch_tool(
                run, call, context, state.turn_id, step_id, state, definition=definition
            )
            if result is None:
                return run, state
        else:
            reason = (
                policy.reason
                if policy.action == ToolPolicyAction.DENY
                else "automatic memory recall requires approval"
            )
            result = ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                content=(TextBlock(text=f"memory recall skipped: {reason}"),),
                error=RuntimeErrorInfo(
                    code="memory.recall_not_authorized",
                    category=ErrorCategory.POLICY_DENIED,
                    message=reason,
                    safe_to_resume=True,
                ),
            )
            run, result = await self._commit_tool_result(
                run,
                call,
                result,
                context,
                state.turn_id,
                step_id=step_id,
                declined=True,
            )
        run, followups = await self._persist_followup_user_messages(
            run, (result,), context, state.turn_id, step_id
        )
        state = state.model_copy(
            update={
                "messages": (
                    *state.messages,
                    self._tool_result_message(result),
                    *followups,
                )
            }
        )
        run = await self._commit_running(
            run,
            context,
            (
                EventDraft(
                    type="step.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    data=StepEventData(state="completed", attempt=1),
                ),
            ),
        )
        return run, state

    async def resume(self, run_id: str, context: RequestContext) -> RunSnapshot:
        return await self.resume_coordinated(run_id, context)

    async def _load_interrupted_run(self, run_id):
        store = self.runtime.session_store
        read_state = getattr(store, "read_interrupted_run_recovery_state", None)
        recovered = await read_state(run_id) if callable(read_state) else None
        run = recovered.run if recovered is not None else await self.runtime.get_run(run_id)
        self._assert_resolved_spec_compatible(run.resolved_spec_hash)
        if run.state not in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
            return run, None, recovered
        command = recovered.command if recovered is not None else await store.get_start_command(run_id)
        return run, command, recovered

    async def recover_interrupted(
        self, run_id: str, context: RequestContext, *, loaded=None
    ) -> RunSnapshot | None:
        """Recover durable loop state without replaying completed side effects.

        Running checkpoints cover model/control work as well as tool batches.
        Legacy Runs without one retain the conservative tool-barrier recovery.
        """

        store = self.runtime.session_store
        run, command, recovered = loaded if loaded is not None else await self._load_interrupted_run(run_id)
        if run.state not in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
            return run
        if command is None:
            raise self._conflict("run.header_not_found", "interrupted Run has no Start command")
        start_command = command
        command = with_session_context(command, run.session_id)
        context = self._context_for_command(context, command)
        read_indexed_events = getattr(store, "read_indexed_run_events", None)
        async def read_current_events(after=0):
            remaining = run.last_run_sequence - after
            if remaining <= 0:
                return ()
            if recovered is not None and callable(read_indexed_events):
                return await read_indexed_events(
                    run_id, run.session_id, after_sequence=after, limit=remaining,
                )
            return await store.read_events(run_id, after_sequence=after, limit=remaining)

        checkpoint = None
        saved_state = None
        delta_only = False
        if run.checkpoint_id is not None:
            checkpoint = recovered.checkpoint if recovered is not None else await store.get_checkpoint(run.checkpoint_id)
            if checkpoint is None:
                raise self._conflict("checkpoint.not_found_for_run", "interrupted Run checkpoint is missing")
            if (checkpoint.checkpoint_codec_version == AgentLoopCheckpointCodec.version
                    and checkpoint.state.get("execution_checkpoint") is True
                    and "recovery_run_prefix" in checkpoint.state
                    and checkpoint.run_sequence <= run.last_run_sequence):
                saved_state = await self._checkpoint_history.decode(checkpoint, context)
                events = await read_current_events(checkpoint.run_sequence)
                delta_only = (
                    saved_state.storage_history_base is not None
                    and saved_state.recovery_run_prefix is not None
                    and len(events) == run.last_run_sequence - checkpoint.run_sequence
                    and all(
                        (event.run_id, event.session_id, event.run_sequence) == (run_id, run.session_id, sequence)
                        for sequence, event in enumerate(events, checkpoint.run_sequence + 1)
                    )
                    and self._can_apply_recovery_delta(events)
                )
        if not delta_only:
            events = await read_current_events()
        if checkpoint is not None:
            resumed_after_checkpoint = any(
                event.type == "run.resumed"
                and event.run_sequence > checkpoint.run_sequence
                for event in events
            )
            if (
                checkpoint.state.get("execution_checkpoint") is True
                or resumed_after_checkpoint
            ):
                if (
                    checkpoint.checkpoint_codec_version
                    != AgentLoopCheckpointCodec.version
                ):
                    raise SageV2Error(
                        RuntimeErrorInfo(
                            code="loop.checkpoint_incompatible",
                            category=ErrorCategory.UNSUPPORTED_SCHEMA,
                            message="running checkpoint codec is unsupported",
                            safe_to_resume=False,
                        )
                    )
                self._assert_resolved_spec_compatible(
                    run.resolved_spec_hash,
                    checkpoint_hash=checkpoint.resolved_spec_hash,
                )
                state = saved_state or await self._checkpoint_history.decode(checkpoint, context)
                if delta_only:
                    self.ledger_rebuilder.restore_storage_base(run_id, state.storage_history_base)
                    prefix = (*state.storage_history_base, *state.recovery_run_prefix)
                elif state.storage_history_base is not None:
                    async def rebuild(command, *, run_id, through_run_sequence=None):
                        return await self.ledger_rebuilder.rebuild_from_storage_base(
                            command, run_id=run_id, base=state.storage_history_base,
                            through_run_sequence=through_run_sequence, events=events,
                        )
                else:
                    rebuild = self.ledger_rebuilder.rebuild
                    prepare = getattr(self.ledger_rebuilder, "prepare_rebuild", None)
                    if callable(prepare):
                        rebuild = await prepare(run_id)
                if not delta_only:
                    prefix = await rebuild(
                        command, run_id=run_id, through_run_sequence=checkpoint.run_sequence,
                    )
                verified_ledger = _LedgerDigest()
                if state.ledger_digest != verified_ledger.calculate(prefix):
                    raise SageV2Error(
                        RuntimeErrorInfo(
                            code="loop.checkpoint_ledger_mismatch",
                            category=ErrorCategory.CORRUPT_STATE,
                            message="canonical Items do not match the running checkpoint ledger",
                            safe_to_resume=False,
                        )
                    )
                messages = prefix if delta_only else await rebuild(command, run_id=run_id)
                del prefix
                await self._restore_skill_state(
                    run_id, checkpoint_state=state.skill_state, legacy=True
                )
                self.tool_selection_policy.restore_expanded_tools(
                    run_id, state.expanded_tool_names
                )
                # Results can land after the model-response checkpoint. Restore
                # expansion from authoritative successful calls, not fresh defaults.
                proposals = {
                    e.data.operation_id: e.data
                    for e in events
                    if e.type == "tool.call.proposed"
                    and isinstance(e.data, ToolEventData)
                }
                for event in events:
                    if (
                        event.type in {"tool.call.succeeded", "tool.call.reconciled"}
                        and isinstance(event.data, ToolEventData)
                        and event.data.error is None
                    ):
                        proposal = proposals.get(event.data.operation_id)
                        if (
                            proposal is not None
                            and proposal.tool_name == "tool_expand_tools"
                        ):
                            self.tool_selection_policy.expand_tools(
                                run_id=run_id,
                                names=tuple(
                                    (proposal.arguments or {}).get("tool_names")
                                    or (proposal.arguments or {}).get("names")
                                    or ()
                                ),
                            )
                if state.self_configuration_revision is not None:
                    if self.self_configuration is None:
                        raise self._conflict(
                            "self_configuration.unavailable",
                            "saved self configuration is unavailable",
                        )
                    await self.self_configuration.verify_checkpoint(
                        run_id, state.self_configuration_revision
                    )
                state = state.model_copy(
                    update={
                        "messages": messages,
                        "pending_questionnaire_completed": (
                            state.pending_questionnaire_completed
                            or self._recovered_questionnaire_completed(
                                run, state, events
                            )
                        ),
                        "expanded_tool_names": self.tool_selection_policy.expanded_tools(
                            run_id
                        ),
                        "total_input_tokens": (state.total_input_tokens if delta_only else 0) + sum(
                            e.data.usage.input_tokens
                            for e in events
                            if isinstance(e.data, UsageEventData)
                        ),
                        "total_output_tokens": (state.total_output_tokens if delta_only else 0) + sum(
                            e.data.usage.output_tokens
                            for e in events
                            if isinstance(e.data, UsageEventData)
                        ),
                    }
                )
                if resumed_after_checkpoint and not checkpoint.state.get(
                    "execution_checkpoint"
                ):
                    resolved = next(
                        (
                            event
                            for event in reversed(events)
                            if event.type == "interaction.resolved"
                            and event.run_sequence > checkpoint.run_sequence
                        ),
                        None,
                    )
                    if resolved is not None:
                        assert isinstance(resolved.data, InteractionEventData)
                        interaction_id = resolved.data.interaction_id
                        resolution = (
                            await self.runtime.session_store.get_interaction_resolution(
                                interaction_id
                            )
                        )
                        return await self._continue_resolved_checkpoint(
                            run, state, resolution, interaction_id, command, context
                        )
                return await self._drive(
                    run, state, context, ledger_hasher=verified_ledger, start_command=start_command,
                )
        await self._restore_skill_state(run_id, legacy=True)
        if any(
            event.type in {"tool.call.succeeded", "tool.call.reconciled"}
            and isinstance(event.data, ToolEventData)
            and event.data.tool_name == "agent_self_configure"
            for event in events
        ):
            if self.self_configuration is None:
                raise self._conflict(
                    "self_configuration.unavailable",
                    "The Run requires its saved self configuration",
                )
            await self.self_configuration.verify_checkpoint(run_id, 0)
        await self._prepare_self_configuration(run_id, context)
        settled_types = {
            "tool.call.succeeded",
            "tool.call.failed",
            "tool.call.cancelled",
            "tool.call.reconciled",
        }
        settled_operations = {
            event.data.operation_id
            for event in events
            if event.type in settled_types
            and isinstance(event.data, ToolEventData)
            and event.data.operation_id is not None
        }
        started = next(
            (
                event
                for event in reversed(events)
                if event.type == "tool.call.started"
                and isinstance(event.data, ToolEventData)
                and event.data.operation_id not in settled_operations
            ),
            None,
        )
        if started is None:
            return None
        tool_data = cast(ToolEventData, started.data)
        assert tool_data.operation_id is not None and tool_data.idempotency_key is not None
        proposal = next(
            (
                event
                for event in reversed(events)
                if event.type == "tool.call.proposed"
                and isinstance(event.data, ToolEventData)
                and event.data.operation_id == tool_data.operation_id
            ),
            None,
        )
        proposal_data = cast(ToolEventData, proposal.data) if proposal is not None else None
        proposal_arguments = proposal_data.arguments if proposal_data is not None else None
        proposal_missing = proposal_arguments is None
        call = ToolCall(
            tool_call_id=tool_data.tool_call_id,
            tool_name=tool_data.tool_name,
            # Dispatch has already crossed the side-effect barrier. A damaged
            # pre-dispatch projection must never turn that into a safe replay.
            arguments=proposal_arguments if proposal_arguments is not None else {},
            operation_id=tool_data.operation_id,
            idempotency_key=tool_data.idempotency_key,
            owner_run_id=run.run_id,
            owner_agent_id=command.agent_id,
            owner_session_id=run.session_id,
        )
        messages = await self.ledger_rebuilder.rebuild(
            command,
            run_id=run_id,
            through_run_sequence=run.last_run_sequence,
        )
        step_number = next(
            (
                event.data.attempt
                for event in reversed(events)
                if event.type == "step.started"
                and event.step_id == started.step_id
                and isinstance(event.data, StepEventData)
            ),
            1,
        )
        state = AgentLoopCheckpointState(
            turn_id=started.turn_id or new_id("turn"),
            step_number=step_number,
            messages=messages,
            model_argument_recovery_attempts=sum(
                event.type == "step.retry_scheduled"
                and isinstance(event.data, StepEventData)
                and event.data.error is not None
                and can_repair_model_arguments(event.data.error)
                for event in events
            ),
            pending_flow_boundary=command.config.flow_boundary,
            pending_response_step_id=started.step_id,
            pending_response_system_requirements=self._system_requirements(messages),
            total_input_tokens=sum(
                event.data.usage.input_tokens
                for event in events
                if isinstance(event.data, UsageEventData)
            ),
            total_output_tokens=sum(
                event.data.usage.output_tokens
                for event in events
                if isinstance(event.data, UsageEventData)
            ),
        )
        if await self._tool_execution_receipt(run, call) is not None:
            return await self._drive(run, state, context)
        try:
            definition = await self.tool_catalog.get_tool(call.tool_name, run_id=run_id)
        except Exception:
            definition = None
        unknown_event = next(
            (
                event
                for event in reversed(events)
                if event.type == "tool.call.unknown"
                and isinstance(event.data, ToolEventData)
                and event.data.operation_id == call.operation_id
            ),
            None,
        )
        unknown_data = cast(ToolEventData, unknown_event.data) if unknown_event is not None else None
        uncertainty = (
            RuntimeErrorInfo(
                code="tool.recovery_ledger_incomplete",
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                message=(
                    "worker restarted after tool dispatch, but the durable "
                    "proposal arguments are unavailable"
                ),
                safe_to_resume=True,
                metadata={
                    "tool_name": call.tool_name,
                    "operation_id": call.operation_id,
                },
            )
            if proposal_missing
            else unknown_data.error
            if unknown_data is not None and unknown_data.error is not None
            else RuntimeErrorInfo(
                code="tool.outcome_unknown_after_worker_restart",
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                message=(
                    "worker restarted after tool dispatch; the external outcome "
                    "must be reconciled"
                ),
                safe_to_resume=True,
                metadata={
                    "tool_name": call.tool_name,
                    "operation_id": call.operation_id,
                },
            )
        )
        if unknown_event is None:
            run = await self._record_tool_unknown(
                run,
                call,
                uncertainty,
                context,
                state.turn_id,
                started.step_id,
            )
        if command.config.autonomous_error_recovery and (
            definition is None or proposal_missing
        ):
            return await self._fail(run, state, started.step_id, uncertainty, context)
        if definition is not None and (
            command.config.autonomous_error_recovery
            or definition.supports_reconciliation
            or definition.resume_strategy == ResumeStrategy.AGENT_RECOVERY
        ):
            run, result = await self._reconcile_or_suspend_tool(
                run,
                call,
                context,
                state.turn_id,
                started.step_id,
                state,
                uncertainty,
                definition=definition,
            )
            if result is None:
                return run
            run, followups = await self._persist_followup_user_messages(
                run, (result,), context, state.turn_id, started.step_id
            )
            state = state.model_copy(
                update={
                    "pending_questionnaire_completed": (
                        self._validated_questionnaire_result(call, result)
                    ),
                    "messages": (
                        *state.messages,
                        self._tool_result_message(result),
                        *followups,
                    ),
                    "expanded_tool_names": (
                        self.tool_selection_policy.expanded_tools(run.run_id)
                    ),
                }
            )
            return await self._drive(run, state, context)
        return await self._suspend_for_tool_uncertainty(
            run,
            state,
            call,
            uncertainty,
            context,
            started.step_id,
            definition,
            supports_reconciliation=(
                definition is not None and definition.supports_reconciliation
            ),
        )

    @staticmethod
    def _can_apply_recovery_delta(events) -> bool:
        # These events cannot change the model ledger or settle a tool. A
        # response, interaction, or tool boundary needs canonical replay.
        return all(
            event.type in {"run.started", "step.started"} or isinstance(event.data, UsageEventData)
            for event in events
        )

    def _recovered_questionnaire_completed(self, run, state, events) -> bool:
        items = {
            event.item_id: event.data.item
            for event in events
            if isinstance(event.data, ItemEventData) and event.data.item is not None
        }
        for event in events:
            data = event.data
            if (
                event.step_id != state.pending_response_step_id
                or event.type not in {"tool.call.succeeded", "tool.call.reconciled"}
                or not isinstance(data, ToolEventData)
                or data.tool_name != "questionnaire_async"
                or data.error is not None
            ):
                continue
            item = items.get(data.result_item_id)
            if item is None or not isinstance(item.data, ToolResultItemData):
                continue
            assert data.operation_id is not None and data.idempotency_key is not None
            call = ToolCall(
                tool_call_id=data.tool_call_id,
                tool_name=data.tool_name,
                arguments={},
                operation_id=data.operation_id,
                idempotency_key=data.idempotency_key,
                owner_run_id=run.run_id,
            )
            result = ToolExecutionResult(
                tool_call_id=data.tool_call_id,
                operation_id=data.operation_id,
                content=item.data.content,
                metadata=item.data.metadata,
                error=item.data.error,
            )
            if self._validated_questionnaire_result(call, result):
                return True
        return False

    async def resume_coordinated(
        self, run_id: str, context: RequestContext, *,
        run: RunSnapshot | None = None, start_command: StartRun | None = None,
    ) -> RunSnapshot:
        """Restore a suspended Loop and finish its pending barrier before driving.

        Approval and uncertain-side-effect checkpoints resume differently. An
        approved call may dispatch for the first time; an uncertain call must be
        reconciled or manually resolved and must never be blindly replayed.
        """

        run = run if run is not None else await self.runtime.get_run(run_id)
        if run.state != RunState.RESUMING or run.suspension_id is None:
            raise self._conflict(
                "loop.run_not_resuming", "run must be resuming with a suspension"
            )
        suspension = await self.runtime.session_store.get_suspension(run.suspension_id)
        checkpoint = await self.runtime.session_store.get_checkpoint(
            suspension.checkpoint_id
        )
        self._assert_resolved_spec_compatible(
            run.resolved_spec_hash,
            checkpoint_hash=checkpoint.resolved_spec_hash,
        )
        if checkpoint.checkpoint_codec_version not in {
            "agent-loop/1",
            "agent-loop/2",
            "agent-loop/3",
            "agent-loop/4",
        }:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="loop.checkpoint_incompatible",
                    category=ErrorCategory.UNSUPPORTED_SCHEMA,
                    message="checkpoint is not an Agent Loop checkpoint",
                )
            )
        state = await self._checkpoint_history.decode(checkpoint, context)
        await self._restore_skill_state(
            run_id, checkpoint_state=state.skill_state, legacy=True
        )
        if state.self_configuration_revision is not None:
            if self.self_configuration is None:
                raise self._conflict(
                    "self_configuration.unavailable",
                    "The Run requires its saved self configuration",
                )
            await self.self_configuration.verify_checkpoint(
                run_id, state.self_configuration_revision
            )
        self.tool_selection_policy.restore_expanded_tools(
            run_id, state.expanded_tool_names
        )
        command = start_command if start_command is not None else await self.runtime.session_store.get_start_command(run_id)
        command = with_session_context(command, run.session_id)
        context = self._context_for_command(context, command)
        await self._prepare_self_configuration(run_id, context)
        if state.storage_history_base is not None and state.recovery_run_prefix is not None:
            self.ledger_rebuilder.restore_storage_base(run_id, state.storage_history_base)
            rebuilt_messages = (*state.storage_history_base, *state.recovery_run_prefix)
        elif state.storage_history_base is None:
            rebuilt_messages = await self.ledger_rebuilder.rebuild(
                command, run_id=run_id, through_run_sequence=checkpoint.run_sequence,
            )
        else:
            rebuilt_messages = await self.ledger_rebuilder.rebuild_from_storage_base(
                command, run_id=run_id, base=state.storage_history_base,
                through_run_sequence=checkpoint.run_sequence,
            )
        rebuilt_digest = self._ledger_digest(rebuilt_messages)
        if state.ledger_digest is not None and state.ledger_digest != rebuilt_digest:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="loop.checkpoint_ledger_mismatch",
                    category=ErrorCategory.CORRUPT_STATE,
                    message=(
                        "canonical Item events do not match the checkpoint ledger "
                        "digest"
                    ),
                    safe_to_resume=False,
                )
            )
        # Old reference checkpoints embedded messages. Prefer canonical events
        # when equivalent, but retain the old payload as a one-time migration
        # fallback if it contains facts (for example old steering input) that
        # were not yet emitted as completed Items.
        if (
            state.state_version == "1"
            and state.messages
            and self._ledger_digest(state.messages) != rebuilt_digest
        ):
            rebuilt_messages = state.messages
        state = state.model_copy(
            update={"messages": rebuilt_messages, "ledger_digest": rebuilt_digest}
        )
        if (
            state.pending_tool_call is not None
            and state.pending_response_step_id is None
        ):
            # Older checkpoints saved only the current barrier, but all calls
            # in its model response are already present in the Item ledger.
            state = state.model_copy(
                update={
                    "pending_response_step_id": state.pending_tool_step_id,
                    "pending_response_system_requirements": self._system_requirements(
                        rebuilt_messages
                    ),
                }
            )
        resolution = None
        if suspension.interaction_id is not None:
            resolution = await self.runtime.session_store.get_interaction_resolution(
                suspension.interaction_id
            )
        run = await self.runtime.mark_resumed(
            run_id=run_id,
            expected_revision=run.revision,
            context=context,
            idempotency_key=f"loop-resumed:{suspension.suspension_id}:{suspension.expected_revision}",
        )
        return await self._continue_resolved_checkpoint(
            run, state, resolution, suspension.interaction_id, command, context
        )

    async def _continue_resolved_checkpoint(
        self, run, state, resolution, interaction_id, command, context
    ) -> RunSnapshot:
        settled = bool(
            state.pending_tool_call is not None
            and any(
                message.tool_call_id == state.pending_tool_call.tool_call_id
                for message in self._pending_response_results(state)
            )
        )
        if settled:
            state = state.model_copy(
                update={
                    "pending_tool_call": None,
                    "pending_tool_policy": None,
                    "pending_tool_phase": None,
                    "pending_tool_step_id": None,
                    "pending_tool_error": None,
                    "pending_tool_result": None,
                    "pending_child_interactions": (),
                }
            )
        if state.pending_tool_call is not None:
            if interaction_id is None:
                raise self._conflict(
                    "loop.interaction_missing",
                    "pending approval tool call has no interaction",
                )
            assert resolution is not None
            if state.pending_tool_phase == "delegation_interaction":
                run, result = await self._resume_delegated_tool(
                    run,
                    state,
                    resolution.decision,
                    resolution.payload,
                    context,
                )
                if result is None:
                    return run
            elif state.pending_tool_phase == "reconciliation":
                run, result = await self._resume_uncertain_tool(
                    run,
                    state,
                    resolution.decision,
                    resolution.payload,
                    context,
                )
                if result is None:
                    return run
            else:
                if resolution.decision == "cancel":
                    return await self._cancel_resolved_interaction(
                        run, interaction_id, context
                    )
                approved = resolution.decision.startswith("approve")
                current_policy = None
                if approved:
                    # Host policy may have tightened while this Run was suspended.
                    # A saved approval cannot override a current DENY.
                    definition = await self.tool_catalog.get_tool(
                        state.pending_tool_call.tool_name, run_id=run.run_id
                    )
                    current_policy = await self.tool_policy.decide(
                        ToolPolicyContext(
                            run_id=run.run_id,
                            actor=context.actor,
                            definition=definition,
                            call=state.pending_tool_call,
                            invocation_mode=command.invocation_mode,
                        )
                    )
                    if current_policy.action == ToolPolicyAction.DENY:
                        approved = False
                        run = await self._record_policy(
                            run,
                            state.pending_tool_call,
                            current_policy,
                            context,
                            state.turn_id,
                            state.pending_tool_step_id,
                        )
                if (
                    approved
                    and resolution.decision == REMEMBER_DECISION
                    and current_policy is not None
                    and current_policy.persistent_approval_allowed
                    and state.pending_tool_policy is not None
                    and current_policy.approval_matcher
                    == state.pending_tool_policy.approval_matcher
                ):
                    # 先记后跑：记忆记录的是用户的授权决定，与工具结果无关；
                    # remember 是幂等的 set，重放 resume 不会重复。
                    run = await self._remember_tool_approval(
                        run, state, resolution, context
                    )
                if approved:
                    run, result = await self._dispatch_tool(
                        run,
                        state.pending_tool_call,
                        context,
                        state.turn_id,
                        state.pending_tool_step_id,
                        state,
                        definition=definition,
                    )
                    if result is None:
                        return run
                else:
                    policy_denied = (
                        current_policy is not None
                        and current_policy.action == ToolPolicyAction.DENY
                    )
                    declined_error = localize_error(
                        RuntimeErrorInfo(
                            code="tool.policy_denied"
                            if policy_denied
                            else "tool.declined",
                            category=ErrorCategory.POLICY_DENIED,
                            message=(
                                current_policy.reason
                                if current_policy is not None and policy_denied
                                else f"tool call declined with {resolution.decision}"
                            ),
                            message_key=None
                            if policy_denied
                            else "error.tool.declined",
                            safe_to_resume=True,
                        ),
                        context.language,
                    )
                    feedback = str(resolution.payload.get("text") or "").strip()
                    declined_content = [TextBlock(text=declined_error.message)]
                    if feedback and resolution.decision == "deny":
                        declined_content.append(
                            TextBlock(
                                text=json.dumps(
                                    {"user_feedback": feedback}, ensure_ascii=False
                                )
                            )
                        )
                    result = ToolExecutionResult(
                        tool_call_id=state.pending_tool_call.tool_call_id,
                        operation_id=state.pending_tool_call.operation_id,
                        content=tuple(declined_content),
                        error=declined_error,
                    )
                    run, result = await self._commit_tool_result(
                        run,
                        state.pending_tool_call,
                        result,
                        context,
                        state.turn_id,
                        step_id=state.pending_tool_step_id,
                        declined=True,
                    )
            run, followups = await self._persist_followup_user_messages(
                run,
                (result,),
                context,
                state.turn_id,
                state.pending_tool_step_id,
            )
            state = state.model_copy(
                update={
                    "messages": (
                        *state.messages,
                        self._tool_result_message(result),
                        *followups,
                    ),
                    "pending_questionnaire_completed": (
                        state.pending_questionnaire_completed
                        or self._validated_questionnaire_result(
                            state.pending_tool_call, result
                        )
                    ),
                    "pending_tool_call": None,
                    "pending_tool_policy": None,
                    "pending_tool_phase": None,
                    "pending_tool_step_id": None,
                    "pending_tool_error": None,
                    "pending_tool_result": None,
                    "pending_child_interactions": (),
                    "expanded_tool_names": (
                        self.tool_selection_policy.expanded_tools(run.run_id)
                    ),
                }
            )
        elif interaction_id is not None and resolution is not None and not settled:
            interaction = await self.runtime.session_store.get_interaction(
                interaction_id
            )
            if interaction.interaction_type == InteractionType.USER_INPUT:
                if resolution.decision == "cancel":
                    return await self._cancel_resolved_interaction(
                        run, interaction.interaction_id, context
                    )
                try:
                    input_items = self._interaction_input_items(
                        resolution.payload,
                        interaction_id=interaction.interaction_id,
                        decision=resolution.decision,
                    )
                except SageV2Error as exc:
                    localized = localize_error(exc.info, context.language)
                    return await self._suspend_for_continuation_interaction(
                        run,
                        state,
                        ContinuationDecision(
                            action=ContinuationAction.REQUEST_INTERACTION,
                            reason_code=exc.info.code,
                            reason=localized.message,
                            interaction=InteractionDraft(
                                interaction_type="interaction_correction",
                                allowed_decisions=("submit", "cancel"),
                                payload={
                                    **recovery_payload(
                                        "recovery.input_prompt",
                                        context.language,
                                        reason_code=exc.info.code,
                                    ),
                                    "error": localized.model_dump(
                                        mode="json", exclude_none=True
                                    ),
                                    "preserve_step_budget": True,
                                },
                            ),
                        ),
                        context,
                        None,
                    )
                if input_items and not any(
                    message.metadata.get("interaction_id") == interaction_id
                    for message in state.messages
                ):
                    run = await self._commit_interaction_input(
                        run,
                        state,
                        input_items,
                        interaction.interaction_id,
                        context,
                    )
                    state = state.model_copy(
                        update={
                            "messages": (
                                *state.messages,
                                *(
                                    ModelMessage(
                                        role=item.role,
                                        content=item.content,
                                        metadata=item.metadata,
                                    )
                                    for item in input_items
                                ),
                            )
                        }
                    )
        return await self._drive(run, state, context)

    async def _create_recovery_scope(self, run, state, command, context):
        from sagents.v2.model.recovery_scope import RecoveryScope
        scope = RecoveryScope(config=command.config.model_recovery, clock=self.clock,
            run_requests=state.model_recovery.run_requests)
        # Auxiliary reservations are durable events, never stale whole-loop
        # checkpoints: a Judge may run after tools have already committed.
        for event in await self.runtime.session_store.read_events(run.run_id):
            error = getattr(event.data, "error", None)
            detail = error.metadata.get("recovery", {}) if error else {}
            scope.run_requests = max(scope.run_requests, detail.get("run_attempts", 0))
            if error and error.metadata.get("episode_closed") and detail.get("episode_key"):
                scope.clear_episode(detail["episode_key"])
                continue
            if detail.get("episode_key"):
                scope.closed_episodes.discard(detail["episode_key"])
                scope.episode_counts[detail["episode_key"]] = max(
                    scope.episode_counts.get(detail["episode_key"], 0), detail.get("attempt", 0))
                if detail.get("deadline"):
                    scope.episode_deadlines[detail["episode_key"]] = datetime.fromisoformat(detail["deadline"])
            if detail.get("auxiliary_key") and detail.get("state"):
                scope.states[detail["auxiliary_key"]] = ModelRecoveryState.model_validate(detail["state"])

        async def persist_auxiliary(key, reservation, error, decision):
            current = await self.runtime.get_run(run.run_id)
            if current.state != RunState.RUNNING:
                raise SageV2Error(RuntimeErrorInfo(code="model.recovery_cancelled",
                    category=ErrorCategory.CANCELLED, message="Model recovery was cancelled"))
            error = error.model_copy(update={"metadata": {**error.metadata,
                "recovery": {"version": "model-recovery/1", **decision.model_dump(mode="json"),
                    "auxiliary_key": key, "state": reservation.model_dump(mode="json"),
                    "attempt": reservation.episode_requests, "run_attempts": reservation.run_requests,
                    "episode_key": scope.step_key, "deadline": reservation.deadline.isoformat() if reservation.deadline else None}}})
            phase = error.metadata.get("recovery_phase", "retry_scheduled")
            await self._commit_running(current, context, (
                EventDraft(type=f"step.{phase}", turn_id=state.turn_id,
                    data=StepEventData(state=phase, attempt=max(1, reservation.episode_requests),
                        retry_at=self.clock() + timedelta(seconds=decision.delay_seconds), error=error)),
            ))
        scope.persist = persist_auxiliary
        scope.step_key = state.model_recovery.logical_call_id or f"{run.run_id}:{state.stage_number}:{state.step_number}"
        # Older checkpoints have counters but no versioned recovery events.
        if scope.step_key not in scope.closed_episodes:
            scope.episode_counts[scope.step_key] = max(scope.episode_counts.get(scope.step_key, 0), state.model_recovery.episode_requests)
        if state.model_recovery.deadline is not None and scope.step_key not in scope.closed_episodes:
            existing_deadline = scope.episode_deadlines.get(scope.step_key)
            scope.episode_deadlines[scope.step_key] = min(existing_deadline, state.model_recovery.deadline) if existing_deadline else state.model_recovery.deadline
        async def record_failed_usage(usage):
            async with scope.reservation_lock:
                current = await self.runtime.get_run(run.run_id)
                if current.state in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                    await self._commit_running(current, context, (
                        EventDraft(type="usage.recorded", turn_id=state.turn_id, data=UsageEventData(usage=usage)),
                    ), expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED})
        scope.record_failed_usage = record_failed_usage
        async def check_call():
            from sagents.v2.runtime.execution.budgets import evaluate_run_budget
            current = await self.runtime.get_run(run.run_id)
            if current.state != RunState.RUNNING:
                raise SageV2Error(RuntimeErrorInfo(code="model.recovery_cancelled",
                    category=ErrorCategory.CANCELLED, message="Model call was cancelled"))
            budget = await evaluate_run_budget(
                self.runtime.session_store, current, self.clock(),
                usage_cache=self._budget_usage_cache, run_command=command,
            )
            if budget.error is not None:
                raise SageV2Error(budget.error)
        scope.check = check_call
        return scope

    async def _drive(
        self,
        run: RunSnapshot,
        state: AgentLoopCheckpointState,
        context: RequestContext,
        *,
        ledger_hasher: _LedgerDigest | None = None,
        start_command: StartRun | None = None,
    ) -> RunSnapshot:
        """Run Steps until completion, failure, or a durable suspension.

        Each iteration has five ordered phases: consume control input, construct
        a model request, commit the streamed response, settle tool calls, and ask
        ContinuationPolicy what happens next. Reordering these phases can expose
        uncommitted output or repeat an external side effect after recovery.
        """


        store = self.runtime.session_store
        if start_command is None:
            start_command = await store.get_start_command(run.run_id)
        command = with_session_context(start_command, run.session_id)
        context = self._context_for_command(context, command)
        max_steps = command.config.max_steps or 24
        empty_response_retries = 0
        context_overflow_retries = 0
        ledger_digest = None
        from sagents.v2.model.recovery_scope import recovery_scope
        from sagents.v2.runtime.artifact.workspace_images import bind_image_workspace
        scope = await self._create_recovery_scope(run, state, command, context)
        ledger = ledger_hasher if ledger_hasher is not None else _LedgerDigest()
        token = _ACTIVE_LEDGER_DIGEST.set(ledger)
        reads = _DriveReads(run.run_id, store, start_command)
        reads_token = _ACTIVE_DRIVE_READS.set(reads)
        try:
            with (
                recovery_scope(scope),
                bind_image_workspace(self.tool_result_runtime),
                reuse_summary_validation(run.run_id),
                reuse_inline_image_checks(),
            ):
                while run.state in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                    scope.step_key = state.model_recovery.logical_call_id or f"{run.run_id}:{state.stage_number}:{state.step_number}"
                    scope.primary_recovery = bool(state.model_recovery.logical_call_id)
                    state = state.model_copy(update={"model_recovery": state.model_recovery.model_copy(
                        update={"run_requests": max(scope.run_requests, state.model_recovery.run_requests)})})
                    iteration = await self._drive_step(run, state, context, command, max_steps,
                        empty_response_retries, context_overflow_retries, ledger_digest)
                    run, state = iteration.run, iteration.state
                    ledger_digest = iteration.ledger_digest
                    empty_response_retries = iteration.empty_response_retries
                    context_overflow_retries = iteration.context_overflow_retries
                    if iteration.stop:
                        return run
        finally:
            ledger.messages = ()
            reads.store = None
            reads.command = None
            reads.response_checkpoint = None
            _ACTIVE_LEDGER_DIGEST.reset(token)
            _ACTIVE_DRIVE_READS.reset(reads_token)
        return run

    async def _drive_step(
        self, run: RunSnapshot, state: AgentLoopCheckpointState,
        context: RequestContext, command: StartRun, max_steps: int,
        empty_response_retries: int, context_overflow_retries: int, ledger_digest: str | None,
    ) -> _DriveIteration:
        from sagents.v2.runtime.execution.budgets import evaluate_run_budget
        if run.state == RunState.SUSPEND_REQUESTED:
            return _DriveIteration(await self._suspend_at_safe_point(run, state, context), state, empty_response_retries, context_overflow_retries, stop=True)
        budget = await evaluate_run_budget(
            self.runtime.session_store, run, self.clock(),
            usage_cache=self._budget_usage_cache, run_command=command,
        )
        if budget.error is not None:
            return _DriveIteration(await self._fail(run, state, None, budget.error, context), state, empty_response_retries, context_overflow_retries, stop=True)
        if state.provider_retry_at is not None:
            delay = max(0, (state.provider_retry_at - self.clock()).total_seconds())
            if budget.deadline is not None:
                delay = min(delay, max(0, (budget.deadline - self.clock()).total_seconds()))
            transient = state.model_recovery.pending_action == ModelRecoveryAction.RETRY_SAME_REQUEST
            if delay > 0 and can_defer_run(run.run_id, model_retry=transient):
                return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
            if command.config.deadline_seconds is not None:
                remaining = command.config.deadline_seconds - max(
                    0, (self.clock() - run.created_at).total_seconds()
                )
                delay = min(delay, max(0, remaining))
            deferred = await self._wait_for_model_retry(run.run_id, delay, transient=transient)
            if deferred:
                return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
            current = await self.runtime.get_run(run.run_id)
            if current.state == RunState.SUSPEND_REQUESTED:
                return _DriveIteration(await self._suspend_at_safe_point(current, state, context), state, empty_response_retries, context_overflow_retries, stop=True)
            if current.state in TERMINAL_RUN_STATES:
                await self._release_run_resources(run.run_id)
                return _DriveIteration(current, state, empty_response_retries, context_overflow_retries, stop=True)
            run = current
            budget = await evaluate_run_budget(
                self.runtime.session_store, run, self.clock(),
                usage_cache=self._budget_usage_cache, run_command=command,
            )
            if budget.error is not None:
                return _DriveIteration(await self._fail(run, state, None, budget.error, context), state, empty_response_retries, context_overflow_retries, stop=True)
            state = state.model_copy(update={
                "provider_retry_at": None, "automatic_resume_at": None,
                "automatic_resume_reason": None,
            })
        elif state.automatic_resume_at is not None:
            state = state.model_copy(update={
                "automatic_resume_at": None, "automatic_resume_reason": None,
            })
        try:
            run = await self._initialize_skills(run, command, context)
        except _SkillInitializationPaused:
            return _DriveIteration(await self._suspend_at_safe_point(await self.runtime.get_run(run.run_id), state, context), state, empty_response_retries, context_overflow_retries, stop=True)
        except Exception as exc:
            return _DriveIteration(await self._fail_skill_initialization(run, state, command, exc, context), state, empty_response_retries, context_overflow_retries, stop=True)
        if state.model_recovery.pending_action is not None and state.model_recovery.dispatch_started:
            # The previous worker could have sent this reserved request. Its
            # allowance stays consumed; never replay it as an uncharged request.
            error = RuntimeErrorInfo(code="model.recovery_interrupted", category=ErrorCategory.VALIDATION,
                message="A model recovery request was interrupted by worker restart.", safe_to_resume=True,
                metadata={"model_failure": ModelFailure(kind=state.model_recovery.pending_kind or ModelFailureKind.UNKNOWN).model_dump(mode="json")})
            run, state, recovered = await self._recover_model_failure(run, state, None, error, command, context)
            return _DriveIteration(run, state, empty_response_retries, context_overflow_retries,
                stop=not recovered or can_defer_run(
                    run.run_id,
                    model_retry=state.model_recovery.pending_action == ModelRecoveryAction.RETRY_SAME_REQUEST,
                ))
        if state.model_recovery.pending_action == ModelRecoveryAction.REPAIR_REQUEST and state.rejected_input_characters is not None:
            request_compression = getattr(self.context_assembler, "request_compression", None)
            if callable(request_compression):
                request_compression(run.run_id)
        await self._prepare_self_configuration(run.run_id, context)
        if self.self_configuration is not None:
            state = state.model_copy(
                update={
                    "self_configuration_revision": self.self_configuration.revision
                }
            )
        ordered_messages = order_tool_context(state.messages)
        if ordered_messages != state.messages:
            ledger_digest = None
            state = state.model_copy(update={"messages": ordered_messages})
        # Phase 1: observe control-plane state only at a safe boundary. A
        # pause never snapshots the middle of arbitrary Python mutation.
        replaying_response = state.pending_response_step_id is not None
        store = self.runtime.session_store
        claimed = None
        if not replaying_response and getattr(store, "supports_steer_revision_snapshot", False) is True:
            claimed = await store.claim_steers(
                run_id=run.run_id,
                expected_revision=None,
                turn_id=state.turn_id,
                context=context,
            )
        current = claimed.run if claimed is not None else await self.runtime.get_run(run.run_id)
        if current.state == RunState.SUSPEND_REQUESTED:
            return _DriveIteration(await self._suspend_at_safe_point(current, state, context), state, empty_response_retries, context_overflow_retries, stop=True)
        if current.state in TERMINAL_RUN_STATES:
            await self._release_run_resources(run.run_id)
            return _DriveIteration(current, state, empty_response_retries, context_overflow_retries, stop=True)
        run = current
        if replaying_response:
            step_id = state.pending_response_step_id
            response = self._pending_response(state)
            system_requirements = state.pending_response_system_requirements
            available_tools = state.pending_response_tool_names or tuple(
                tool.name
                for tool in await self.tool_catalog.list_tools(run_id=run.run_id)
            )
        else:
            if claimed is None:
                claimed = await store.claim_steers(
                    run_id=run.run_id,
                    expected_revision=run.revision,
                    turn_id=state.turn_id,
                    context=context,
                )
            if claimed.entries:
                # Steering is appended to the model ledger in durable inbox
                # order. It is not an Interaction reply and does not resume a
                # suspended Run by itself.
                run = claimed.run
                ledger_digest = None
                steering_messages = tuple(
                    ModelMessage(
                        role=item.role,
                        content=item.content,
                        metadata={
                            **item.metadata,
                            "steer_id": entry.steer_id,
                            "steer_inbox_sequence": entry.inbox_sequence,
                            "steer_run_id": run.run_id,
                        },
                    )
                    for entry in claimed.entries
                    for item in entry.input
                )
                state = state.model_copy(
                    update={"messages": (*state.messages, *steering_messages)}
                )
            step_id = new_id("step")
            run = await self._commit_running(
                run,
                context,
                (
                    EventDraft(
                        type="step.started",
                        turn_id=state.turn_id,
                        step_id=step_id,
                        data=StepEventData(
                            state="started", attempt=state.step_number
                        ),
                    ),
                ),
                recovery_state=state,
                ledger_digest=ledger_digest,
            )
            # Phase 2: ContextAssembler creates the provider-facing projection.
            # The raw ledger and canonical RuntimeEvents are left unchanged.
            # Resume/recovery can use a fresh engine whose selection plugin has
            # no process-local preparation state. Expanded tools were restored
            # from the checkpoint; prepare the current catalog before select().
            try:
                await self._prepare_tool_selection(
                    command=command,
                    run_id=run.run_id,
                    messages=state.messages,
                    language=context.language,
                )
                prepared_step = await self.step_request_builder.prepare(
                    command=command,
                    run_id=run.run_id,
                    turn_id=state.turn_id,
                    step_id=step_id,
                    messages=state.messages,
                    pending_continuation_reason=state.pending_continuation_reason,
                    language=context.language,
                    **({"run_snapshot": run} if self._builtin_step_request_builder else {}),
                )
            except SageV2Error as exc:
                run = await self.runtime.get_run(run.run_id)
                if self._provider_retry_allowed(exc.info, command, state):
                    run, state = await self._schedule_provider_retry(
                        run, state, step_id, exc.info, command, context
                    )
                    if can_defer_run(run.run_id, model_retry=True):
                        return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
                    return _DriveIteration(run, state, empty_response_retries, context_overflow_retries)
                return _DriveIteration(await self._fail(run, state, step_id, exc.info, context), state, empty_response_retries, context_overflow_retries, stop=True)
            except Exception as exc:
                return _DriveIteration(await self._fail(run, state, step_id, RuntimeErrorInfo(code='loop.request_preparation_failed', category=ErrorCategory.PROVIDER_PERMANENT, message=exception_diagnostic_message(exc), safe_to_resume=True), context), state, empty_response_retries, context_overflow_retries, stop=True)
            request = prepared_step.request
            with measure_framework_phase("model_budget_check"):
                budget = await evaluate_run_budget(
                    self.runtime.session_store, run, self.clock(),
                    usage_cache=self._budget_usage_cache, run_command=command,
                )
            if budget.error is not None:
                return _DriveIteration(await self._fail(run, state, step_id, budget.error, context), state, empty_response_retries, context_overflow_retries, stop=True)
            if budget.remaining_tokens is not None:
                request = request.model_copy(update={"max_output_tokens": min(
                    request.max_output_tokens or budget.remaining_tokens,
                    budget.remaining_tokens,
                )})
            with measure_framework_phase("model_dispatch_control_read"):
                run = await self.runtime.get_run(run.run_id)
            tools = prepared_step.tools
            system_requirements = self._system_requirements(request.messages)
            available_tools = tuple(tool.name for tool in tools)
            request_size = None
            reads = _ACTIVE_DRIVE_READS.get()
            response_checkpoint = None
            try:
                # Phase 3: deltas are emitted as replay-buffered events, followed
                # by completed Items that are authoritative for final content.
                if state.rejected_input_characters is not None:
                    request_size = self._request_characters(request.messages)
                    if request_size >= state.rejected_input_characters:
                        raise SageV2Error(RuntimeErrorInfo(code="model.context_irreducible",
                            category=ErrorCategory.VALIDATION, message="Context recovery did not reduce the rejected input."))
                if state.model_recovery.pending_action is not None:
                    state = state.model_copy(update={"model_recovery": state.model_recovery.model_copy(update={"dispatch_started": True})})
                    run = await self._commit_running(run, context, (), recovery_state=state)
                run, response, partial_suspension = await self._stream_model(
                    run, request, context, state, step_id
                )
            except SageV2Error as exc:
                # The stream may have flushed deltas and cancelled partial
                # Items before raising; use its latest durable revision.
                run = await self.runtime.get_run(run.run_id)
                if run.state == RunState.SUSPEND_REQUESTED:
                    return _DriveIteration(await self._suspend_at_safe_point(run, state.model_copy(update={'retry_model_step': True}), context), state, empty_response_retries, context_overflow_retries, stop=True)
                if run.state in TERMINAL_RUN_STATES:
                    return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
                if request_size is None:
                    request_size = self._request_characters(request.messages)
                run, state, recovered = await self._recover_model_failure(
                    run, state, step_id, exc.info.model_copy(update={"metadata": {
                        **exc.info.metadata, "request_characters": request_size}}), command, context
                )
                return _DriveIteration(run, state, empty_response_retries, context_overflow_retries,
                    stop=not recovered or can_defer_run(
                    run.run_id,
                    model_retry=state.model_recovery.pending_action == ModelRecoveryAction.RETRY_SAME_REQUEST,
                ))
            except Exception as exc:
                return _DriveIteration(await self._fail(run, state, step_id, RuntimeErrorInfo(code='model.provider_error', category=ErrorCategory.PROVIDER_PERMANENT, message=str(exc), safe_to_resume=True), context), state, empty_response_retries, context_overflow_retries, stop=True)
            finally:
                if reads is not None and reads.store is store and reads.run_id == run.run_id:
                    response_checkpoint = reads.response_checkpoint
                    reads.response_checkpoint = None
            if partial_suspension is not None:
                return _DriveIteration(partial_suspension, state, empty_response_retries, context_overflow_retries, stop=True)
            assert response is not None
            observe_response = getattr(
                self.step_request_builder, "observe_response", None
            )
            if observe_response is not None:
                observe_response(request, response)
            empty_response_retries = 0
            context_overflow_retries = 0
            next_call = {
                "model_recovery": state.model_recovery.next_call(),
                "provider_retry_attempts": 0,
                "rejected_input_characters": None,
            }
            if (
                response_checkpoint is not None
                and response_checkpoint[0] is response
                and response_checkpoint[1].pending_response_step_id == step_id
            ):
                state = response_checkpoint[1].model_copy(update={
                    **next_call,
                    "pending_response_system_requirements": system_requirements,
                    "pending_response_tool_names": available_tools,
                })
            else:
                state = self._state_after_model_response(
                    state.model_copy(update=next_call), response, step_id,
                    system_requirements, available_tools,
                )
            response_checkpoint = None

        questionnaire_completed = state.pending_questionnaire_completed
        completed_tool_results: list[ToolExecutionResult] = []
        read_tools: set[str] = set()
        if response.tool_calls:
            budget = await evaluate_run_budget(
                self.runtime.session_store, run, self.clock(),
                usage_cache=self._budget_usage_cache, run_command=command,
            )
            if budget.error is not None:
                return _DriveIteration(await self._fail(run, state, step_id, budget.error, context), state, empty_response_retries, context_overflow_retries, stop=True)
            # Phase 4: proposal and policy decision are committed before any
            # external ToolExecutor receives the call.
            settled = {
                message.tool_call_id
                for message in self._pending_response_results(state)
            }
            prepared_calls: list[ToolCall] = []
            prepared_definitions: dict[str, ToolDefinition] = {}
            approval_calls: list[tuple[ToolCall, ToolPolicyDecision]] = []
            crossed = await self._crossed_tool_calls(run, step_id) if replaying_response else {}
            authorization_drafts: tuple[EventDraft, ...] = ()
            immediate_dispatch = (
                len(response.tool_calls) == 1
                and not replaying_response
            )
            for model_call in response.tool_calls:
                if model_call.tool_call_id in settled:
                    continue
                if model_call.tool_call_id in crossed:
                    prepared_calls.append(crossed[model_call.tool_call_id])
                    continue
                try:
                    definition = await self.tool_catalog.get_tool(
                        model_call.name, run_id=run.run_id
                    )
                except SageV2Error as exc:
                    if exc.info.code == "tool.not_found":
                        # A rejected name has never crossed the execution barrier.
                        # Settle it as Tool feedback, then execute valid siblings.
                        call = ToolCall(
                            tool_call_id=model_call.tool_call_id,
                            tool_name=model_call.name,
                            arguments=model_call.arguments,
                            operation_id=new_id("operation"),
                            idempotency_key=f"{run.run_id}:{model_call.tool_call_id}",
                            owner_run_id=run.run_id,
                            owner_agent_id=command.agent_id,
                            owner_session_id=run.session_id,
                        )
                        run = await self._record_tool_proposal(
                            run, call, context, state.turn_id, step_id
                        )
                        error = RuntimeErrorInfo(
                            code="tool.not_found",
                            category=ErrorCategory.VALIDATION,
                            message=f"Tool {model_call.name!r} is unavailable. Use an exact available Tool name: {', '.join(available_tools)}. No execution occurred.",
                            safe_to_resume=True,
                            metadata={
                                "side_effect_state": "not_applied",
                                "tool_execution_started": False,
                            },
                        )
                        result = ToolExecutionResult(
                            tool_call_id=call.tool_call_id,
                            operation_id=call.operation_id,
                            error=error,
                            content=(TextBlock(text=error.message),),
                        )
                        run, result = await self._commit_tool_result(
                            run,
                            call,
                            result,
                            context,
                            state.turn_id,
                            step_id=step_id,
                        )
                        state = state.model_copy(
                            update={
                                "messages": (
                                    *state.messages,
                                    self._tool_result_message(result),
                                )
                            }
                        )
                        completed_tool_results.append(result)
                        continue
                    return _DriveIteration(await self._fail(run, state, step_id, exc.info, context), state, empty_response_retries, context_overflow_retries, stop=True)
                if definition.side_effect_level.value in {"read", "none"}:
                    read_tools.add(definition.name)
                tool_call = ToolCall(
                    tool_call_id=model_call.tool_call_id,
                    tool_name=model_call.name,
                    arguments=apply_system_context_overrides(
                        definition, model_call.arguments, command.config.metadata
                    ),
                    operation_id=new_id("operation"),
                    idempotency_key=f"{run.run_id}:{model_call.tool_call_id}",
                    owner_run_id=run.run_id,
                    owner_agent_id=command.agent_id,
                    owner_session_id=run.session_id,
                )
                with measure_framework_phase("tool_policy_wall"):
                    run, policy, authorization_drafts = await self._authorize_tool_call(
                        run, tool_call, definition, context, state.turn_id, step_id,
                        command.invocation_mode, immediate_dispatch=immediate_dispatch,
                    )
                if policy.action == ToolPolicyAction.DENY:
                    denied = localize_error(
                        RuntimeErrorInfo(
                            code="tool.policy_denied",
                            category=ErrorCategory.POLICY_DENIED,
                            message=policy.reason,
                            safe_to_resume=True,
                        ),
                        context.language,
                    )
                    result = ToolExecutionResult(
                        tool_call_id=tool_call.tool_call_id,
                        operation_id=tool_call.operation_id,
                        content=(TextBlock(text=denied.message),),
                        error=denied,
                    )
                    run, result = await self._commit_tool_result(
                        run,
                        tool_call,
                        result,
                        context,
                        state.turn_id,
                        step_id=step_id,
                        declined=True,
                    )
                    state = state.model_copy(
                        update={
                            "messages": (
                                *state.messages,
                                self._tool_result_message(result),
                            )
                        }
                    )
                    completed_tool_results.append(result)
                    continue
                if policy.action == ToolPolicyAction.REQUIRE_INTERACTION:
                    approval_calls.append((tool_call, policy))
                else:
                    prepared_calls.append(tool_call)
                    prepared_definitions[tool_call.tool_call_id] = definition

            run, state, batch_results = await self._execute_tool_batch(
                run, prepared_calls, crossed, context, state, step_id,
                definitions=prepared_definitions,
            )
            completed_tool_results.extend(batch_results.values())
            questionnaire_completed = state.pending_questionnaire_completed
            if run.state in TERMINAL_RUN_STATES:
                return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
            for tool_call in prepared_calls:
                if tool_call.tool_call_id in batch_results:
                    continue
                run, result = await self._dispatch_tool(
                    run, tool_call, context, state.turn_id, step_id, state,
                    definition=prepared_definitions.get(tool_call.tool_call_id),
                    authorization_drafts=authorization_drafts,
                )
                if result is None:
                    return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
                questionnaire_completed = (
                    questionnaire_completed
                    or self._validated_questionnaire_result(tool_call, result)
                )
                # Persist supplemental context before a later sibling can
                # suspend, so resume cannot lose an already-settled result's context.
                run, followups = await self._persist_followup_user_messages(
                    run, (result,), context, state.turn_id, step_id
                )
                state = state.model_copy(
                    update={
                        "pending_questionnaire_completed": questionnaire_completed,
                        "messages": order_tool_context(
                            (
                                *state.messages,
                                self._tool_result_message(result),
                                *followups,
                            )
                        ),
                        "expanded_tool_names": (
                            self.tool_selection_policy.expanded_tools(run.run_id)
                        ),
                    }
                )
                completed_tool_results.append(
                    result.model_copy(
                        update={
                            "metadata": {
                                key: value
                                for key, value in result.metadata.items()
                                if key != "followup_user_message"
                            },
                        }
                    )
                )
            if run.state == RunState.SUSPEND_REQUESTED:
                run, followups = await self._persist_followup_user_messages(
                    run, completed_tool_results, context, state.turn_id, step_id
                )
                state = state.model_copy(
                    update={
                        "messages": (*state.messages, *followups),
                    }
                )
                return _DriveIteration(await self._suspend_at_safe_point(run, state, context), state, empty_response_retries, context_overflow_retries, stop=True)
            if approval_calls:
                tool_call, policy = approval_calls[0]
                run, followups = await self._persist_followup_user_messages(
                    run, completed_tool_results, context, state.turn_id, step_id
                )
                state = state.model_copy(
                    update={
                        "messages": (*state.messages, *followups),
                        "pending_tool_call": tool_call,
                        "pending_tool_policy": policy,
                        "pending_tool_phase": "approval",
                        "pending_tool_step_id": step_id,
                    }
                )
                return _DriveIteration(await self._suspend_for_tool_approval(run, state, policy, context, step_id), state, empty_response_retries, context_overflow_retries, stop=True)
            run, followups = await self._persist_followup_user_messages(
                run,
                completed_tool_results,
                context,
                state.turn_id,
                step_id,
            )
            if followups:
                state = state.model_copy(
                    update={"messages": (*state.messages, *followups)}
                )

        state = state.model_copy(
            update={"messages": order_tool_context(state.messages)}
        )
        state = inspection_progress(
            state, response, completed_tool_results, read_tools
        )
        if response.tool_calls:
            signature = tool_cycle_fingerprint(response, self._pending_response_results(state))
            state = state.model_copy(update={
                "response_fingerprints": (
                    (*state.response_fingerprints, signature)[-48:] if signature else ()
                ),
            })
        repeated = repeated_cycles(state.response_fingerprints)
        budget = await evaluate_run_budget(
            self.runtime.session_store, run, self.clock(),
            usage_cache=self._budget_usage_cache, run_command=command,
        )
        if budget.error is not None:
            return _DriveIteration(await self._fail(run, state, step_id, budget.error, context), state, empty_response_retries, context_overflow_retries, stop=True)
        signals = await self._continuation_signals(run.run_id, state)
        # Phase 5: completion is policy, not an implicit consequence of EOF
        # or a provider finish_reason.
        continuation_context = ContinuationContext(
            run_id=run.run_id,
            step_number=state.step_number,
            max_steps=max_steps,
            response=response,
            ledger=await self._windowed_ledger(command, run.run_id, state.messages),
            language=run_prompt_language(command.config.metadata),
            agent_system_requirements=system_requirements,
            available_tools=available_tools,
            pending_tool_calls=0,
            repeated_fingerprint_count=repeated,
            no_progress_steps=state.no_progress_steps,
            explicit_status=signals.explicit_status,
            explicit_status_note=signals.explicit_status_note,
            requested_interaction=signals.interaction,
            flow_boundary=signals.flow_boundary,
            elapsed_seconds=max(
                0.0, (self.clock() - run.created_at).total_seconds()
            ),
            deadline_seconds=command.config.deadline_seconds,
            total_tokens=state.total_input_tokens + state.total_output_tokens,
            max_total_tokens=(
                command.config.max_total_tokens
                or command.config.metadata.get("max_total_tokens")
            ),
        )
        failed_tool_results = [
            result for result in completed_tool_results if result.error is not None
        ]
        invalid_tool_results = [result for result in completed_tool_results if result.error is not None
            and result.error.code in {"tool.not_found", "tool.arguments_invalid", "tool.input_schema_invalid"}]
        from sagents.v2.model.recovery_scope import current_recovery_scope
        scope = current_recovery_scope()
        if (
            scope is not None
            and not invalid_tool_results
            and not (command.config.autonomous_error_recovery and failed_tool_results)
            and response.termination.value != "truncated"
            and f"{scope.step_key}:output_repair" not in scope.states
        ):
            await scope.finish_episode()
            scope.primary_recovery = False
            if questionnaire_completed:
                # The policy path refreshes the Run after the decision.
                run = await self.runtime.get_run(run.run_id)
        if invalid_tool_results:
            decision = ContinuationDecision(action=ContinuationAction.CONTINUE_STEP,
                reason_code="tool.validation_retry", reason="Correct the failed calls using the available tool schemas and recorded validation feedback. Reuse successful sibling results; do not repeat completed operations.")
        elif questionnaire_completed:
            # Match the established questionnaire_async contract: a
            # successfully validated result is a terminal boundary for this
            # Run, while the answer arrives as the next user turn. The
            # durable Tool result remains the UI's questionnaire source.
            decision = ContinuationDecision(
                action=ContinuationAction.COMPLETE_RUN,
                reason_code="tool.questionnaire_ready",
                reason="validated questionnaire is awaiting the next user turn",
                metadata={
                    "source": "questionnaire_async",
                    "awaiting_user_input": True,
                },
            )
        else:
            try:
                decision = await self.continuation_policy.decide(continuation_context)
            except Exception as exc:
                run = await self.runtime.get_run(run.run_id)
                error = exc.info if isinstance(exc, SageV2Error) else RuntimeErrorInfo(
                    code="model.internal_error", category=ErrorCategory.PROVIDER_PERMANENT,
                    message="The continuation evaluator failed unexpectedly.", safe_to_resume=True)
                return _DriveIteration(await self._fail(run, state, step_id, error, context),
                    state, empty_response_retries, context_overflow_retries, stop=True)
            run = await self.runtime.get_run(run.run_id)
        if command.config.autonomous_error_recovery and decision.reason_code not in {
            "budget.max_steps",
            "status.missing_at_limit",
        }:
            from sagents.v2.agent.autonomous_recovery import autonomous_continuation

            decision = autonomous_continuation(decision)
        if (
            decision.action == ContinuationAction.CONTINUE_STEP
            and decision.reason_code
            in {
                "response.output_limit",
                "openui.validation_retry",
                "output.self_check_retry",
                "tool.validation_retry",
                "loop.inspection_correction",
                "loop.pattern_correction",
                "agent.autonomous_repair",
            }
        ) or (
            command.config.autonomous_error_recovery
            and failed_tool_results
            and (
                decision.action == ContinuationAction.CONTINUE_STEP
                or (
                    decision.reason_code
                    in {"budget.max_steps", "status.missing_at_limit"}
                    and command.config.automatic_stage_continuation
                )
            )
        ):
            from sagents.v2.model.recovery_scope import reserve_additional_request, current_recovery_scope
            try:
                await reserve_additional_request(
                    "arguments" if "validation" in decision.reason_code or "self_check" in decision.reason_code else "continuation",
                    purpose="output_repair")
                run = await self.runtime.get_run(run.run_id)
                scope = current_recovery_scope()
                if scope:
                    state = state.model_copy(update={"model_recovery": state.model_recovery.model_copy(update={
                        "logical_call_id": scope.step_key, "run_requests": scope.run_requests,
                        "episode_requests": scope.episode_counts.get(scope.step_key, 0),
                        "deadline": scope.episode_deadlines.get(scope.step_key),
                    })})
            except SageV2Error as exc:
                run = await self.runtime.get_run(run.run_id)
                return _DriveIteration(await self._fail(run, state, step_id, exc.info, context),
                    state, empty_response_retries, context_overflow_retries, stop=True)
        if decision.usage.input_tokens or decision.usage.output_tokens:
            state = state.model_copy(
                update={
                    "total_input_tokens": state.total_input_tokens
                    + decision.usage.input_tokens,
                    "total_output_tokens": state.total_output_tokens
                    + decision.usage.output_tokens,
                }
            )
        if (
            command.config.autonomous_error_recovery
            and decision.reason_code in {"budget.max_steps", "status.missing_at_limit"}
            and (repeated >= 6 or state.no_progress_steps >= 12)
        ):
            decision = decision.model_copy(
                update={
                    "action": ContinuationAction.FAIL,
                    "reason_code": "loop.no_progress",
                    "interaction": None,
                    "reason": "Repeated operations made no progress. Automatic recovery stopped; existing results are preserved.",
                }
            )
        advance_stage = (
            decision.action == ContinuationAction.REQUEST_INTERACTION
            and decision.reason_code in {"budget.max_steps", "status.missing_at_limit"}
            and command.config.automatic_stage_continuation
            and command.config.flow_boundary is None
            and (command.config.max_stages is None or state.stage_number < command.config.max_stages)
            and (command.config.deadline_seconds is None or continuation_context.elapsed_seconds < command.config.deadline_seconds)
            and (continuation_context.max_total_tokens is None or state.total_input_tokens + state.total_output_tokens < continuation_context.max_total_tokens)
        )
        if advance_stage:
            decision = decision.model_copy(update={
                "action": ContinuationAction.CONTINUE_STEP,
                "reason_code": "stage.continue",
                "reason": "continue the task in the next checkpointed execution stage",
                "interaction": None,
            })
        if command.config.autonomous_error_recovery:
            from sagents.v2.agent.autonomous_recovery import autonomous_continuation

            decision = autonomous_continuation(decision)
            if decision.action in {
                ContinuationAction.COMPLETE_RUN,
                ContinuationAction.COMPLETE_TURN,
                ContinuationAction.HANDOFF,
            }:
                if await self._unresolved_tool_effects(run):
                    decision = decision.model_copy(
                        update={
                            "action": ContinuationAction.FAIL,
                            "reason_code": "tool.outcome_unverified",
                            "reason": "A tool operation may have applied but its outcome could not be verified. Recorded results are preserved; the operation was not repeated.",
                        }
                    )
        decision_drafts = self._continuation_drafts(decision, state.turn_id, step_id)
        if decision.action != ContinuationAction.CONTINUE_STEP:
            run = await self._commit_running(run, context, decision_drafts)
        state = state.model_copy(
            update={
                "pending_response_step_id": None,
                "pending_response_system_requirements": "",
                "pending_response_tool_names": (),
                "pending_questionnaire_completed": False,
            }
        )
        if decision.reason_code in {"flow.node_complete", "flow.node_continue"}:
            state = state.model_copy(update={"pending_flow_boundary": None})
        if decision.action in {ContinuationAction.COMPLETE_RUN, ContinuationAction.COMPLETE_TURN, ContinuationAction.HANDOFF}:
            try:
                completed = await self._complete(run, state, step_id, context)
            except SageV2Error as exc:
                if exc.info.code != "background.instructions_pending":
                    raise
                decision = decision.model_copy(update={
                    "action": ContinuationAction.CONTINUE_STEP,
                    "reason_code": "background.instructions_pending",
                    "reason": "The user added instructions while this task was responding.",
                })
                decision_drafts = self._continuation_drafts(decision, state.turn_id, step_id)
            else:
                return _DriveIteration(completed, state, empty_response_retries, context_overflow_retries, stop=True)
        if decision.action == ContinuationAction.FAIL:
            return _DriveIteration(await self._fail(run, state, step_id, decision.error or RuntimeErrorInfo(code=decision.reason_code, category=ErrorCategory.VALIDATION, message=decision.reason, safe_to_resume=True), context), state, empty_response_retries, context_overflow_retries, stop=True)
        if advance_stage:
            completed_step = state.step_number
            state = state.model_copy(update={
                "stage_number": state.stage_number + 1, "step_number": 1,
                "automatic_resume_at": self.clock(),
                "automatic_resume_reason": "stage.continue",
                "pending_continuation_reason": (
                    "Continue the original task from the saved results. "
                    "This is a new execution stage, not a new user request. "
                    "Preserve completed work and verify remaining requirements."
                ),
            })
            run = await self._commit_running(
                run, context, (*decision_drafts, EventDraft(
                    type="step.completed", turn_id=state.turn_id, step_id=step_id,
                    data=StepEventData(state="completed", attempt=completed_step),
                ), EventDraft(
                    type="step.retry_scheduled", turn_id=state.turn_id, step_id=step_id,
                    data=StepEventData(state="stage_scheduled", attempt=state.stage_number, retry_at=state.automatic_resume_at),
                ),), recovery_state=state,
            )
            if can_defer_run(run.run_id):
                return _DriveIteration(run, state, empty_response_retries, context_overflow_retries, stop=True)
            return _DriveIteration(run, state, empty_response_retries, context_overflow_retries)
        if decision.action == ContinuationAction.REQUEST_INTERACTION:
            return _DriveIteration(await self._suspend_for_continuation_interaction(run, state, decision, context, step_id), state, empty_response_retries, context_overflow_retries, stop=True)
        continuation_reason = None
        if (
            decision.action == ContinuationAction.CONTINUE_STEP
            and decision.reason
            and decision.reason_code
            in {
                "response.output_limit",
                "agent.autonomous_repair",
                "plan.explanation_required",
                "plan.required",
                "goal.explanation_required",
                "goal.incomplete",
                "judge.continue",
                "judge.explanation_required",
                "judge.v1_must_continue",
                "openui.validation_retry",
                "output.self_check_retry",
            }
        ):
            continuation_reason = self._normalized_continuation_reason(
                decision.reason,
                limit=6000
                if decision.reason_code
                in {"openui.validation_retry", "output.self_check_retry"}
                else 240,
            )
        continuation_drafts: tuple[EventDraft, ...] = ()
        if continuation_reason and decision.reason_code.startswith("judge."):
            guidance = DefaultAgentStepRequestBuilder._continuation_message(
                continuation_reason, run_prompt_language(command.config.metadata)
            )
            guidance = guidance.model_copy(update={"metadata": {
                key: value for key, value in guidance.metadata.items()
                if key != "inference_view_only"
            }})
            item_id = new_id("item")
            item = self._item(
                item_id, run.run_id, state.turn_id, step_id,
                MessageItemData(role=guidance.role, content=guidance.content,
                                metadata=guidance.metadata),
            ).model_copy(update={"visibility": Visibility.MODEL_VISIBLE})
            continuation_drafts = (EventDraft(
                type="message.completed", turn_id=state.turn_id, step_id=step_id,
                item_id=item_id, data=ItemEventData(operation="completed", item=item),
            ),)
            state = state.model_copy(update={"messages": (*state.messages, guidance)})
            # The canonical message and checkpoint commit together. The next
            # request reads the ledger instead of injecting a second copy.
            continuation_reason = None
        state = state.model_copy(
            update={
                "step_number": state.step_number + 1,
                # Kept in the checkpoint schema only for compatibility with
                # runs created before Tool choice became explicitly auto.
                "force_tool_choice_required_next": False,
                "pending_continuation_reason": continuation_reason,
            }
        )
        # The next step can reuse this digest if ordering and steering leave
        # the ledger intact. Only the digest crosses the iteration boundary.
        next_ledger_digest = self._ledger_digest(state.messages)
        run = await self._commit_running(
            run,
            context,
            (
                *decision_drafts,
                *continuation_drafts,
                EventDraft(
                    type="step.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    data=StepEventData(
                        state="completed", attempt=state.step_number - 1
                    ),
                ),
            ),
            recovery_state=state,
            ledger_digest=next_ledger_digest,
        )
        return _DriveIteration(
            run, state, empty_response_retries, context_overflow_retries,
            ledger_digest=next_ledger_digest,
        )

    def _state_after_model_response(
        self, state, response, step_id, requirements, tools
    ) -> AgentLoopCheckpointState:
        messages = state.messages
        if response.text or response.tool_calls or response.provider_state:
            messages = (
                *messages,
                ModelMessage(
                    role="assistant",
                    content=(TextBlock(text=response.text),) if response.text else (),
                    tool_calls=response.tool_calls,
                    provider_state=response.provider_state,
                ),
            )
        return state.model_copy(
            update={
                "messages": messages,
                "total_input_tokens": state.total_input_tokens
                + response.usage.input_tokens,
                "total_output_tokens": state.total_output_tokens
                + response.usage.output_tokens,
                "response_fingerprints": (
                    state.response_fingerprints if response.tool_calls else (
                        *state.response_fingerprints,
                        self._response_fingerprint(response),
                    )[-48:]
                ),
                "retry_model_step": False,
                "provider_retry_attempts": 0,
                "provider_retry_at": None,
                "force_tool_choice_required_next": False,
                "pending_continuation_reason": None,
                "pending_response_step_id": step_id,
                "pending_response_finish_reason": response.finish_reason,
                "pending_response_has_message": bool(
                    response.text or response.tool_calls or response.provider_state
                ),
                "pending_response_system_requirements": requirements,
                "pending_response_tool_names": tuple(tools),
            }
        )

    @staticmethod
    def _pending_response_results(
        state: AgentLoopCheckpointState,
    ) -> tuple[ModelMessage, ...]:
        """Results from this response only; call IDs may recur in older steps."""
        for index in range(len(state.messages) - 1, -1, -1):
            if state.messages[index].role == "assistant":
                return tuple(
                    message
                    for message in state.messages[index + 1 :]
                    if message.role == "tool"
                )
        return ()

    @staticmethod
    def _pending_response(state: AgentLoopCheckpointState) -> ModelResponse:
        """Rebuild the unfinished batch without copying ledger text into checkpoints."""
        message = (
            next(
                (
                    message
                    for message in reversed(state.messages)
                    if message.role == "assistant"
                ),
                None,
            )
            if state.pending_response_has_message
            else None
        )
        return ModelResponse(
            response_id=state.pending_response_step_id or "recovered-response",
            text=""
            if message is None
            else "\n".join(
                block.text for block in message.content if isinstance(block, TextBlock)
            ),
            tool_calls=() if message is None else message.tool_calls,
            finish_reason=state.pending_response_finish_reason,
            provider_state={} if message is None else message.provider_state,
        )

    @staticmethod
    def _system_requirements(messages: tuple[ModelMessage, ...]) -> str:
        values = []
        for message in messages:
            if message.role not in {"system", "developer"}:
                continue
            values.extend(
                block.text for block in message.content if isinstance(block, TextBlock)
            )
        return "\n".join(value for value in values if value.strip())

    @staticmethod
    def _normalized_continuation_reason(reason: str, *, limit: int = 240) -> str | None:
        value = " ".join(str(reason or "").split()).strip()
        if not value:
            return None
        return value[:limit].replace("<", "[").replace(">", "]").strip()

    async def _continuation_signals(
        self, run_id: str, state: AgentLoopCheckpointState
    ) -> ContinuationSignals:
        """Resolve typed host/Tool signals without inferring them from text."""

        signals = ContinuationSignals(flow_boundary=state.pending_flow_boundary)
        if self.continuation_signal_provider is None:
            return signals
        external = self.continuation_signal_provider(run_id)
        if inspect.isawaitable(external):
            external = await external
        if not isinstance(external, ContinuationSignals):
            raise TypeError(
                "continuation signal provider must return ContinuationSignals"
            )
        return signals.model_copy(
            update={
                "explicit_status": external.explicit_status,
                "explicit_status_note": external.explicit_status_note,
                "interaction": external.interaction,
                "flow_boundary": external.flow_boundary or signals.flow_boundary,
            }
        )

    @staticmethod
    def _validated_questionnaire_result(
        call: ToolCall, result: ToolExecutionResult
    ) -> bool:
        if call.tool_name != "questionnaire_async" or result.error is not None:
            return False
        payload = None
        for block in result.content:
            if isinstance(block, JsonBlock) and isinstance(block.value, dict):
                payload = block.value
                break
            if not isinstance(block, TextBlock) or not block.text.strip():
                continue
            try:
                value = json.loads(block.text)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                payload = value
                break
        if not isinstance(payload, dict):
            return False
        questions = payload.get("questions")
        return (
            payload.get("success") is True
            and payload.get("validation_passed") is True
            and isinstance(questions, list)
            and bool(questions)
            and payload.get("should_end") is True
        )

    async def _stream_model(self, run, request, context, state, step_id) -> tuple[RunSnapshot, ModelResponse | None, RunSnapshot | None]:
        from functools import partial

        from sagents.v2.runtime.artifact import SessionArtifactStore
        from sagents.v2.runtime.artifact.video_storage import bind_video_copy_owner

        session_store = self.runtime.session_store
        if getattr(session_store, "supports_video_copy_cleanup", False) is not True:
            return await self.stream_model_step(run, request, context, state, step_id)
        with bind_video_copy_owner(
            run.run_id, SessionArtifactStore(session_store, run.run_id),
            partial(session_store.run_with_hosted_video_copy, run.run_id),
        ):
            return await self.stream_model_step(run, request, context, state, step_id)

    async def _recover_model_failure(self, run, state, step_id, error, command, context):
        import random
        config = command.config.model_recovery
        now = self.clock()
        recovery = state.model_recovery
        from sagents.v2.model.recovery_scope import current_recovery_scope
        scope = current_recovery_scope()
        if scope is not None:
            recovery = recovery.model_copy(update={
                "run_requests": max(recovery.run_requests, scope.run_requests),
                "episode_requests": max(recovery.episode_requests, scope.episode_counts.get(scope.step_key, 0)),
                "deadline": recovery.deadline or scope.episode_deadlines.get(scope.step_key),
            })
        usage = UsageSummary.model_validate(error.metadata.get("usage") or {})
        state = state.model_copy(update={
            "total_input_tokens": state.total_input_tokens + usage.input_tokens,
            "total_output_tokens": state.total_output_tokens + usage.output_tokens,
        })
        run = await self._commit_running(run, context, (
            EventDraft(type="usage.recorded", turn_id=state.turn_id, step_id=step_id,
                data=UsageEventData(usage=usage)),
        ))
        max_tokens = command.config.max_total_tokens or command.config.metadata.get("max_total_tokens")
        if max_tokens and state.total_input_tokens + state.total_output_tokens >= max_tokens:
            error = RuntimeErrorInfo(code="budget.max_tokens", category=ErrorCategory.VALIDATION,
                message="The run token budget has been exhausted.")
        if can_repair_model_arguments(error) and state.step_number >= (command.config.max_steps or 24):
            error = error.model_copy(update={"retryable": False,
                "metadata": {**error.metadata, "model_failure": {
                    "kind": "budget", "phase": "response"}}})
        if command.config.deadline_seconds is not None:
            deadline = run.created_at + timedelta(seconds=command.config.deadline_seconds)
            if recovery.deadline is None or deadline < recovery.deadline:
                recovery = recovery.model_copy(update={"deadline": deadline})
        decision = ModelRecoveryPolicy().decide(error, recovery, config, now=now,
            blocked=state.pending_tool_call is not None or state.pending_response_step_id is not None,
            can_compress=callable(getattr(self.context_assembler, "request_compression", None)),
            jitter=random.uniform(0, 0.25))
        if decision.action == ModelRecoveryAction.STOP_WITH_EXPLANATION:
            if decision.reason == "retry_after_exceeds_deadline" and command.config.deadline_seconds is not None:
                error = error.model_copy(update={"code": "budget.deadline", "message": "Insufficient run time remains for model recovery."})
            error = error.model_copy(update={"metadata": {**error.metadata,
                "recovery": {"version": "model-recovery/1", **decision.model_dump(mode="json"),
                    "attempt": recovery.episode_requests, "run_attempts": recovery.run_requests},
                "transparent_retries_exhausted": recovery.episode_requests,
                **recovery.first_failure_metadata()}})
            return await self._fail(run, state, step_id, error, context), state, False
        recovery = reserve_recovery(recovery, decision, config, now=now,
            logical_call_id=scope.step_key if scope else step_id, error=error)
        if scope is not None:
            recovery = scope.account(recovery)
        delay = max(decision.delay_seconds * self._PROVIDER_RETRY_BASE_SECONDS,
                    failure_from_error(error).retry_after_seconds or 0)
        retry_at = now + timedelta(seconds=delay)
        state = state.model_copy(update={
            "model_recovery": recovery,
            "rejected_input_characters": error.metadata.get("request_characters")
                if decision.counter == "context" else state.rejected_input_characters,
            "pending_continuation_reason": (
                argument_recovery_guidance(error) if can_repair_model_arguments(error)
                else decision.guidance or state.pending_continuation_reason),
            "step_number": state.step_number + (1 if can_repair_model_arguments(error) else 0),
            "model_argument_recovery_attempts": state.model_argument_recovery_attempts + (1 if can_repair_model_arguments(error) else 0),
            "retry_model_step": True, "provider_retry_at": retry_at,
            "automatic_resume_at": retry_at, "automatic_resume_reason": "model.recovery",
            "provider_retry_attempts": recovery.counts.get("transient", 0),
        })
        error = error.model_copy(update={"metadata": {**error.metadata,
            "transparent_retry_attempt": recovery.counts[decision.counter],
            "transparent_retry_limit": decision.limit, "retry_delay_seconds": delay,
            "automatic_recovery": True,
            "recovery": {"version": "model-recovery/1", **decision.model_dump(mode="json"),
                "attempt": recovery.episode_requests, "run_attempts": recovery.run_requests,
                "episode_key": scope.step_key if scope else recovery.logical_call_id,
                "deadline": recovery.deadline.isoformat() if recovery.deadline else None},
        }})
        run = await self._commit_running(run, context, (
            EventDraft(type="step.retry_scheduled", turn_id=state.turn_id, step_id=step_id,
                data=StepEventData(state="retry_scheduled", attempt=recovery.episode_requests,
                    retry_at=retry_at, error=error)),
        ), recovery_state=state)
        if decision.action == ModelRecoveryAction.REPAIR_REQUEST:
            self.context_assembler.request_compression(run.run_id)
        return run, state, True

    @staticmethod
    def _provider_retry_allowed(error, command, state) -> bool:
        return ModelRecoveryPolicy().decide(error, state.model_recovery,
            command.config.model_recovery, now=datetime.now(timezone.utc),
            blocked=state.pending_tool_call is not None or state.pending_response_step_id is not None,
        ).action == ModelRecoveryAction.RETRY_SAME_REQUEST

    async def _schedule_provider_retry(self, run, state, step_id, error, command, context):
        run, state, _ = await self._recover_model_failure(run, state, step_id, error, command, context)
        return run, state

    async def _wait_for_model_retry(self, run_id, delay, *, transient: bool) -> bool:
        until = asyncio.get_running_loop().time() + delay
        with model_retry_wait_scope():
            while (remaining := until - asyncio.get_running_loop().time()) > 0:
                await asyncio.sleep(min(0.1, remaining))
                if (await self.runtime.get_run(run_id)).state != RunState.RUNNING:
                    return False
                if transient and can_defer_run(run_id, model_retry=True):
                    return True
        return False

    async def _control_aware_model_events(self, stream, run, command, recovery_deadline=None) -> AsyncGenerator[tuple[ModelStreamEvent | None, RunSnapshot | None], None]:
        """Poll durable control/deadline state without cancelling socket reads."""

        from sagents.v2.runtime.execution.budgets import evaluate_run_budget

        from contextlib import AsyncExitStack
        from sagents.v2.model.recovery_scope import current_recovery_scope
        async with AsyncExitStack() as stack:
            scope = current_recovery_scope()
            if scope is not None:
                await stack.enter_async_context(scope.enforce_deadline())
            budget = await evaluate_run_budget(
                self.runtime.session_store, run, self.clock(),
                check_tokens=False, run_command=command,
            )
            iterator = stream.__aiter__()
            pending = None
            poll_seconds = 0.1
            try:
                while True:
                    if pending is None:
                        pending = asyncio.create_task(anext(iterator))
                    timeout = poll_seconds
                    deadline_expired = False
                    if budget.deadline is not None:
                        remaining = (budget.deadline - self.clock()).total_seconds()
                        if remaining <= 0:
                            deadline_expired = True
                            timeout = 0
                        else:
                            timeout = min(timeout, remaining)
                    if recovery_deadline is not None:
                        remaining = (recovery_deadline - self.clock()).total_seconds()
                        if remaining <= 0:
                            raise SageV2Error(RuntimeErrorInfo(code="model.recovery_exhausted",
                                category=ErrorCategory.VALIDATION, message="Model recovery deadline reached"))
                        timeout = min(timeout, remaining)
                    done, _ = await asyncio.wait({pending}, timeout=timeout)
                    if done:
                        try:
                            event = pending.result()
                        except StopAsyncIteration:
                            return
                        pending = None
                        yield event, None
                        continue
                    if deadline_expired:
                        expired = await evaluate_run_budget(
                            self.runtime.session_store, run, self.clock(),
                            check_tokens=False, run_command=command,
                        )
                        if expired.error is not None:
                            raise SageV2Error(expired.error)
                    current = await self.runtime.get_run(run.run_id)
                    if current.state != RunState.RUNNING:
                        yield None, current
                        return
            finally:
                if pending is not None and not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def stream_model_step(self, run, request, context, state, step_id) -> tuple[RunSnapshot, ModelResponse | None, RunSnapshot | None]:
        """Normalize one provider stream into canonical Item lifecycle events.

        A cooperative pause closes the provider stream, commits any visible
        partial Items as SUSPENDED, and checkpoints `retry_model_step=True`.
        Tool execution has not started at this point, so retrying the model Step
        is safe after resume.
        """

        text_item_id = new_id("item")
        reasoning_item_id = new_id("item")
        text = ""
        reasoning = ""
        text_started = False
        reasoning_started = False
        response = None
        from sagents.v2.model.stream_errors import normalized_model_stream
        stream = normalized_model_stream(self.model, request)
        command = await _driving_command(self.runtime.session_store, run.run_id)
        command = with_session_context(command, run.session_id)
        show_reply = True if (
            self.stream_conversation_replies
            and command.parent_run_id is None
            and command.background_of_run_id is None
            and command.background_delivery_of is None
        ) else None
        controlled_events = self._control_aware_model_events(stream, run, command, state.model_recovery.deadline)

        async def commit_delta_batch(batch_run, drafts):
            return await self.runtime.session_store.commit_model_stream_batch(
                run=batch_run,
                drafts=drafts,
                context=context,
                idempotency_key=new_id("loop_commit"),
            )

        batcher = StreamEventBatcher(run, commit_delta_batch)
        monotonic = asyncio.get_running_loop().time
        next_control_read = 0.0
        try:
            async for model_event, observed_run in controlled_events:
                current = run
                # Delta batches validate their revision and execution fence.
                # Refresh control while streaming and before the final response,
                # instead of doing a distributed read for every token.
                if observed_run is not None or monotonic() >= next_control_read or (
                    model_event is not None and model_event.kind == ModelEventKind.COMPLETED
                ):
                    current = observed_run or await self.runtime.get_run(run.run_id)
                    await batcher.observe_run(current)
                    next_control_read = monotonic() + 0.1
                if current.state == RunState.SUSPEND_REQUESTED:
                    run = await batcher.flush()
                    current = await self.runtime.get_run(run.run_id)
                    if text or reasoning:
                        drafts = []
                        if text:
                            drafts.append(
                                self._partial_item_draft(
                                    run.run_id,
                                    state.turn_id,
                                    step_id,
                                    text_item_id,
                                    text,
                                    reasoning=False,
                                )
                            )
                        if reasoning:
                            drafts.append(
                                self._partial_item_draft(
                                    run.run_id,
                                    state.turn_id,
                                    step_id,
                                    reasoning_item_id,
                                    reasoning,
                                    reasoning=True,
                                )
                            )
                        current = await self._commit_running(
                            current,
                            context,
                            tuple(drafts),
                            expected_states={RunState.SUSPEND_REQUESTED},
                        )
                    suspended = await self._suspend_at_safe_point(
                        current,
                        state.model_copy(update={"retry_model_step": True}),
                        context,
                    )
                    return suspended, None, suspended
                if current.state in TERMINAL_RUN_STATES:
                    return current, None, current
                run = current
                if model_event is None:
                    continue
                if model_event.kind == ModelEventKind.TEXT_DELTA:
                    text += model_event.delta or ""
                    if command.background_delivery_of is not None:
                        continue
                    drafts = []
                    if not text_started:
                        drafts.append(
                            EventDraft(
                                type="message.started",
                                turn_id=state.turn_id,
                                step_id=step_id,
                                item_id=text_item_id,
                                data=ItemEventData(operation="started"),
                            )
                        )
                        text_started = True
                    drafts.append(
                        EventDraft(
                            type="message.delta",
                            turn_id=state.turn_id,
                            step_id=step_id,
                            item_id=text_item_id,
                            data=ItemEventData(
                                operation="delta", delta=model_event.delta,
                                display_in_conversation=show_reply,
                            ),
                        )
                    )
                    for draft in drafts:
                        run = await batcher.add(draft)
                elif model_event.kind == ModelEventKind.REASONING_DELTA:
                    drafts = []
                    if not reasoning_started:
                        drafts.append(
                            EventDraft(
                                type="reasoning.started",
                                turn_id=state.turn_id,
                                step_id=step_id,
                                item_id=reasoning_item_id,
                                data=ItemEventData(operation="started"),
                            )
                        )
                        reasoning_started = True
                    reasoning += model_event.delta or ""
                    drafts.append(
                        EventDraft(
                            type="reasoning.delta",
                            turn_id=state.turn_id,
                            step_id=step_id,
                            item_id=reasoning_item_id,
                            data=ItemEventData(
                                operation="delta", delta=model_event.delta
                            ),
                        )
                    )
                    for draft in drafts:
                        run = await batcher.add(draft)
                else:
                    response = model_event.response
            if response is None:
                raise SageV2Error(
                    RuntimeErrorInfo(
                        code="model.stream_incomplete",
                        category=ErrorCategory.PROVIDER_TRANSIENT,
                        message="model stream ended without a completed response",
                        retryable=True,
                        safe_to_resume=True,
                        metadata={
                            "response_started": text_started or reasoning_started
                        },
                    )
                )
            if response is not None:
                if command.background_delivery_of is not None:
                    original = response.text or text
                    text = clean_delivery_text(original)
                    if response.text:
                        response = response.model_copy(update={"text": text})
                    if original.strip() and not text.strip():
                        raise SageV2Error(RuntimeErrorInfo(
                            code="model.delivery_protocol_output",
                            category=ErrorCategory.PROVIDER_PERMANENT,
                            message="The model returned tool protocol instead of a delivery.",
                        ))
                if text and not response.text:
                    response = ModelResponse.model_validate({
                        **response.model_dump(), "text": text, "termination": None,
                    })
                checked_response(response, request)
        except SageV2Error as exc:
            # Some protocols send content only in the terminal envelope. Keep
            # that evidence as interrupted output even when validation rejects it.
            if response is not None:
                if command.background_delivery_of is None:
                    text = text or response.text
                else:
                    text = ""
                reasoning = reasoning or response.reasoning
                text_started = text_started or bool(text)
                reasoning_started = reasoning_started or bool(reasoning)
            if (
                can_repair_model_arguments(exc.info)
                or "model_failure" in exc.info.metadata
                or (
                    exc.info.category
                    in {ErrorCategory.PROVIDER_TRANSIENT, ErrorCategory.RATE_LIMITED}
                    and exc.info.retryable
                )
                or (
                    exc.info.code == "model.context_window_exceeded"
                    and exc.info.retryable
                )
            ):
                run = await batcher.flush()
                current = await self.runtime.get_run(run.run_id)
                if current.state == RunState.RUNNING:
                    cancelled_drafts = tuple(
                        self._partial_item_draft(
                            run.run_id,
                            state.turn_id,
                            step_id,
                            item_id,
                            content,
                            reasoning=is_reasoning,
                            status=ItemStatus.CANCELLED,
                        )
                        for item_id, content, is_reasoning, started in (
                            (text_item_id, text, False, text_started),
                            (reasoning_item_id, reasoning, True, reasoning_started),
                        )
                        if started
                    )
                    if cancelled_drafts:
                        run = await self._commit_running(current, context, cancelled_drafts)
                        await batcher.observe_run(run)
            if text_started or reasoning_started:
                raise SageV2Error(
                    exc.info.model_copy(
                        update={
                            "metadata": {**exc.info.metadata, "response_started": True,
                                "model_failure": failure_from_error(exc.info).model_copy(update={
                                    "response_started": True, "has_text": bool(text), "has_reasoning": bool(reasoning),
                                }).model_dump(mode="json")},
                        }
                    )
                ) from exc
            raise
        finally:
            try:
                with measure_framework_phase("model_stream_final_flush"):
                    run = await batcher.flush()
            finally:
                with measure_framework_phase("model_stream_close"):
                    try:
                        # Stop the pending `anext` task before asking its source
                        # stream to close; Python async generators reject aclose
                        # while an iteration task is still running.
                        await controlled_events.aclose()
                    finally:
                        # Provider streams may own sockets/tasks. A persistence
                        # error while flushing must not bypass their cleanup.
                        closer = getattr(stream, "aclose", None)
                        if closer is not None:
                            await closer()
        assert response is not None
        # Some providers leave the final text empty and deliver it only as
        # deltas. The response checkpoint must describe the exact committed Item.
        if text and not response.text:
            response = response.model_copy(update={"text": text})
        drafts: list[EventDraft] = []
        if response.reasoning or reasoning_started:
            reasoning_text = response.reasoning or reasoning
            item = self._item(
                reasoning_item_id,
                run.run_id,
                state.turn_id,
                step_id,
                ReasoningItemData(content=(TextBlock(text=reasoning_text),)),
            )
            drafts.append(
                EventDraft(
                    type="reasoning.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    item_id=reasoning_item_id,
                    data=ItemEventData(operation="completed", item=item),
                )
            )
        if response.text or text_started or response.provider_state:
            text_value = response.text or text
            item = self._item(
                text_item_id,
                run.run_id,
                state.turn_id,
                step_id,
                MessageItemData(
                    role="assistant",
                    content=((TextBlock(text=text_value),) if text_value else ()),
                    provider_state=response.provider_state,
                ),
            )
            drafts.append(
                EventDraft(
                    type="message.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    item_id=text_item_id,
                    data=ItemEventData(
                        operation="completed", item=item,
                        display_in_conversation=show_reply,
                    ),
                )
            )
        for model_call in response.tool_calls:
            item_id = new_id("item")
            item = self._item(
                item_id,
                run.run_id,
                state.turn_id,
                step_id,
                ToolCallItemData(
                    tool_call_id=model_call.tool_call_id,
                    tool_name=model_call.name,
                    arguments=model_call.arguments,
                ),
            )
            drafts.append(
                EventDraft(
                    type="item.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    item_id=item_id,
                    data=ItemEventData(operation="completed", item=item),
                )
            )
        drafts.append(
            EventDraft(
                type="usage.recorded",
                turn_id=state.turn_id,
                step_id=step_id,
                data=UsageEventData(usage=response.usage),
            )
        )
        with measure_framework_phase("model_response_checkpoint_wall"):
            recovery_state = self._state_after_model_response(
                state, response, step_id, self._system_requirements(request.messages),
                tuple(tool.name for tool in request.tools),
            )
            run = await self._commit_running(
                run, context, tuple(drafts), recovery_state=recovery_state
            )
        reads = _ACTIVE_DRIVE_READS.get()
        if (
            self._builtin_step_request_builder
            and reads is not None
            and reads.store is self.runtime.session_store
            and reads.run_id == run.run_id
        ):
            reads.response_checkpoint = response, recovery_state
        return run, response, None

    async def _authorize_tool_call(
        self, run, call, definition, context, turn_id, step_id, invocation_mode,
        *, immediate_dispatch=False,
    ) -> tuple[RunSnapshot, ToolPolicyDecision, tuple[EventDraft, ...]]:
        proposal = self._tool_proposal(call, turn_id, step_id)
        # Opt in per implementation. Custom policies may observe the published
        # proposal while deciding. Both paths persist the decision before dispatch.
        batch = (
            "batch_proposal_with_decision" in vars(type(self.tool_policy))
            and self.tool_policy.batch_proposal_with_decision
        )
        if not batch:
            run = await self._commit_running(run, context, (proposal,))
        policy = await self.tool_policy.decide(ToolPolicyContext(
            run_id=run.run_id, actor=context.actor, definition=definition, call=call,
            invocation_mode=invocation_mode,
        ))
        policy = await self._consult_approval_memory(run, policy)
        decision = self._tool_policy_draft(policy, turn_id, step_id)
        drafts = (proposal, decision) if batch else (decision,)
        if batch and immediate_dispatch and policy.action == ToolPolicyAction.ALLOW:
            return run, policy, drafts
        run = await self._commit_running(run, context, drafts)
        return run, policy, ()

    @staticmethod
    def _tool_proposal(call, turn_id, step_id) -> EventDraft:
        return EventDraft(
            type="tool.call.proposed",
            turn_id=turn_id,
            step_id=step_id,
            data=ToolEventData(
                tool_call_id=call.tool_call_id,
                tool_name=call.tool_name,
                state="proposed",
                operation_id=call.operation_id,
                idempotency_key=call.idempotency_key,
                arguments=call.arguments,
            ),
        )

    async def _record_tool_proposal(self, run, call, context, turn_id, step_id) -> RunSnapshot:
        return await self._commit_running(run, context, (self._tool_proposal(call, turn_id, step_id),))

    @staticmethod
    def _tool_policy_draft(policy, turn_id, step_id) -> EventDraft:
        payload = policy.interaction_payload
        return EventDraft(
            type="policy.decision.recorded",
            turn_id=turn_id,
            step_id=step_id,
            data=PolicyEventData(
                decision_id=policy.decision_id,
                decision=policy.action.value,
                policy_version=policy.policy_version,
                reason=policy.reason,
                remembered_by=payload.get("remembered_by"),
                remembered_scope=payload.get("remembered_scope"),
            ),
        )

    async def _record_policy(self, run, call, policy, context, turn_id, step_id) -> RunSnapshot:
        return await self._commit_running(run, context, (self._tool_policy_draft(policy, turn_id, step_id),))

    async def _consult_approval_memory(self, run, policy) -> ToolPolicyDecision:
        """用会话内已记住的审批收敛决定；未命中则补上 approve_and_remember 选项。

        只收紧不放宽：只有策略已经判定 REQUIRE_INTERACTION 且允许记住的调用
        才会查记忆，DENY（缺 scope、plan 模式、assessor 拒绝）永远不被记忆覆盖。
        """

        if (
            self.approval_memory is None
            or policy.action != ToolPolicyAction.REQUIRE_INTERACTION
            or not policy.persistent_approval_allowed
            or policy.approval_matcher is None
        ):
            return policy
        remembered = await self.approval_memory.lookup(
            session_id=run.session_id, matcher=policy.approval_matcher
        )
        if remembered is not None:
            return policy.model_copy(
                update={
                    "action": ToolPolicyAction.ALLOW,
                    "reason": (
                        f"approved earlier in this {remembered.scope} by "
                        f"{remembered.remembered_by}: {remembered.matcher.summary}"
                    ),
                    "allowed_decisions": (),
                    "interaction_payload": {
                        **policy.interaction_payload,
                        "remembered_by": remembered.remembered_by,
                        "remembered_scope": remembered.scope,
                        "remembered_at": remembered.remembered_at.isoformat(),
                    },
                }
            )
        allowed = list(policy.allowed_decisions)
        if REMEMBER_DECISION not in allowed:
            position = (
                allowed.index("approve_once") + 1 if "approve_once" in allowed else 0
            )
            allowed.insert(position, REMEMBER_DECISION)
        return policy.model_copy(
            update={
                "allowed_decisions": tuple(allowed),
                "interaction_payload": {
                    **policy.interaction_payload,
                    "persistent_approval_allowed": True,
                    "approval_scopes": sorted(self.approval_memory.supported_scopes),
                },
            }
        )

    async def _remember_tool_approval(self, run, state, resolution, context) -> RunSnapshot:
        """approve_and_remember：把匹配器写入审批记忆并留下审计事件。"""

        policy = state.pending_tool_policy
        if (
            self.approval_memory is None
            or policy is None
            or policy.approval_matcher is None
            or not policy.persistent_approval_allowed
        ):
            # 没有记忆端口或策略不允许记住：宿主自行处理（例如写回自己的配置）。
            return run
        supported = self.approval_memory.supported_scopes
        requested = str(resolution.payload.get("scope") or "session")
        # 不支持的作用域一律收紧到 session，绝不放宽。
        scope = requested if requested in supported else "session"
        approval = RememberedApproval(
            matcher=policy.approval_matcher,
            scope=cast(ApprovalScope, scope),
            remembered_at=self.clock(),
            remembered_by=context.actor.principal_id,
        )
        await self.approval_memory.remember(
            session_id=run.session_id, approval=approval
        )
        return await self._commit_running(
            run,
            context,
            (
                EventDraft(
                    type="policy.approval.remembered",
                    turn_id=state.turn_id,
                    step_id=state.pending_tool_step_id,
                    data=PolicyEventData(
                        decision_id=policy.decision_id,
                        decision=REMEMBER_DECISION,
                        policy_version=policy.policy_version,
                        reason=approval.matcher.summary,
                        remembered_by=approval.remembered_by,
                        remembered_scope=scope,
                    ),
                ),
            ),
        )

    async def _dispatch_tool(
        self, run, call, context, turn_id, step_id=None, state=None, *,
        definition: ToolDefinition | None = None,
        authorization_drafts: tuple[EventDraft, ...] = (),
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        if authorization_drafts:
            return await self._dispatch_tool_call(
                run, call, context, turn_id, step_id, state,
                definition=definition, authorization_drafts=authorization_drafts,
            )
        return await self.dispatch_tool_call(
            run, call, context, turn_id, step_id=step_id, state=state,
            definition=definition,
        )

    async def _execute_tool_with_control(
        self, run, call, context, *, definition: ToolDefinition, state=None
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        """Interrupt only when both Tool metadata and Executor permit it."""

        from sagents.v2.runtime.execution.budgets import evaluate_run_budget

        store = self.runtime.session_store
        command = await _driving_command(store, run.run_id)
        budget = await evaluate_run_budget(
            store, run, self.clock(), check_tokens=False, run_command=command
        )
        if call.tool_name == "search_memory" and state is not None and state.pending_response_step_id is not None:
            restore_history_search = getattr(self.context_assembler, "restore_history_search", None)
            if restore_history_search is not None:
                await restore_history_search(
                    with_session_context(command, run.session_id), state.messages, run_id=run.run_id
                )
        if call.tool_name == "analyze_audio":
            from sagents.v2.tool.contracts import remote_audio_input

            capabilities = await media_capabilities(
                self.model, command.config.model_bindings.get("primary", "primary")
            )
            token = remote_audio_input.set(
                capabilities is not None and capabilities.supports_remote_audio_input
            )
            try:
                execution = asyncio.create_task(self.tool_executor.execute(call, context))
            finally:
                remote_audio_input.reset(token)
        else:
            execution = asyncio.create_task(self.tool_executor.execute(call, context))
        cancellable = definition.cancel_semantics in {
            CancelSemantics.COOPERATIVE,
            CancelSemantics.FORCEABLE,
        }
        cancel = getattr(self.tool_executor, "cancel", None)
        monitor_control = cancellable and callable(cancel)
        try:
            while True:
                if not monitor_control:
                    return run, await execution
                done, _ = await asyncio.wait({execution}, timeout=0.1)
                if done:
                    # The owner refreshes once before settling the result.
                    return run, execution.result()
                current = await self.runtime.get_run(run.run_id)
                deadline_expired = (
                    budget.deadline is not None and self.clock() >= budget.deadline
                )
                if current.state == RunState.RUNNING and not deadline_expired:
                    continue
                if (
                    current.state
                    not in {
                        RunState.SUSPEND_REQUESTED,
                        *TERMINAL_RUN_STATES,
                    }
                    and not deadline_expired
                ):
                    continue
                cancellation = await cast(Callable[..., Awaitable[ToolCancellationResult]], cancel)(call.operation_id, context)
                if cancellation.state == ToolCancellationState.CANCELLED:
                    execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
                    if current.state in TERMINAL_RUN_STATES:
                        return current, None
                    error = (
                        RuntimeErrorInfo(
                            code="budget.deadline",
                            category=ErrorCategory.VALIDATION,
                            message=tr("error.budget.deadline", context.language),
                            safe_to_resume=True,
                        )
                        if deadline_expired
                        else RuntimeErrorInfo(
                            code="tool.cancelled_for_pause",
                            category=ErrorCategory.CANCELLED,
                            message=(
                                "tool execution was cooperatively cancelled for pause"
                            ),
                            safe_to_resume=True,
                        )
                    )
                    return current, ToolExecutionResult(
                        tool_call_id=call.tool_call_id,
                        operation_id=call.operation_id,
                        content=(TextBlock(text=error.message),),
                        error=error,
                        metadata={"cancellation_confirmed": True},
                    )
                if cancellation.state == ToolCancellationState.UNKNOWN:
                    # The original execution channel is still our strongest
                    # evidence source. Keep waiting for it; if it fails with an
                    # uncertain-side-effect error, the normal reconcile path
                    # records that fact without duplicating the operation.
                    monitor_control = False
                    continue
                # TOO_LATE/NOT_SUPPORTED means the operation must settle; do
                # not keep issuing cancellation requests on every poll.
                monitor_control = False
        finally:
            if not execution.done():
                # This only runs when the parent task itself is torn down. It
                # does not claim that the external side effect was cancelled.
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)

    def _apply_tool_expansion(self, call, result) -> None:
        if result.error is None and call.tool_name == "tool_expand_tools":
            requested_names = call.arguments.get("tool_names")
            if requested_names is None:
                requested_names = call.arguments.get("names")
            if isinstance(requested_names, (list, tuple)):
                self.tool_selection_policy.expand_tools(
                    run_id=call.owner_run_id,
                    names=tuple(
                        name for name in requested_names if isinstance(name, str)
                    ),
                )

    async def _crossed_tool_calls(self, run, step_id) -> dict[str, ToolCall]:
        """Original calls that crossed the durable barrier, never safe to replay."""
        events = await self.runtime.session_store.read_events(run.run_id)
        command = await self.runtime.session_store.get_start_command(run.run_id)
        proposals = {
            event.data.operation_id: event.data
            for event in events
            if event.type == "tool.call.proposed"
            and event.step_id == step_id
            and isinstance(event.data, ToolEventData)
        }
        calls = {}
        for event in events:
            if event.type != "tool.call.started" or event.step_id != step_id or not isinstance(event.data, ToolEventData):
                continue
            data = event.data
            assert data.operation_id is not None and data.idempotency_key is not None
            proposal = proposals.get(data.operation_id)
            calls[data.tool_call_id] = ToolCall(
                tool_call_id=data.tool_call_id,
                tool_name=data.tool_name,
                arguments=proposal.arguments
                if proposal and proposal.arguments is not None
                else {},
                operation_id=data.operation_id,
                idempotency_key=data.idempotency_key,
                owner_run_id=run.run_id,
                owner_agent_id=command.agent_id,
                owner_session_id=run.session_id,
            )
        return calls

    async def _tool_execution_receipt(self, run, call) -> ToolExecutionResult | None:
        events = await self.runtime.session_store.read_events(run.run_id)
        for event in reversed(events):
            if (
                event.type == "tool.call.received"
                and isinstance(event.data, ToolEventData)
                and event.data.operation_id == call.operation_id
            ):
                result = ToolExecutionResult.model_validate(event.data.execution_result)
                if not result.metadata.get("delegation_deferred_until"):
                    return result
        return None

    async def _awaits_deferred_delegation(self, run, call) -> bool:
        """True when this call's latest receipt is a durable delegation wait."""
        events = await self.runtime.session_store.read_events(run.run_id)
        for event in reversed(events):
            if (
                event.type == "tool.call.received"
                and isinstance(event.data, ToolEventData)
                and event.data.operation_id == call.operation_id
            ):
                result = ToolExecutionResult.model_validate(event.data.execution_result)
                return bool(result.metadata.get("delegation_deferred_until"))
        return False

    async def _execute_tool_batch(
        self, run, calls, crossed, context, state, step_id, *,
        definitions: dict[str, ToolDefinition],
    ) -> tuple[RunSnapshot, AgentLoopCheckpointState, dict[str, ToolExecutionResult]]:
        """Execute siblings concurrently; one owner serializes durable receipts.

        All receipts are durable before any result can suspend the whole Run.
        Recovery consumes receipts or reconciles started operations, never
        repeats a side effect merely because a sibling needed user input.
        """
        if len(calls) <= 1:
            return run, state, {}
        command = await _driving_command(self.runtime.session_store, run.run_id)
        if command.config.autonomous_error_recovery:
            if await self._unresolved_tool_effects(run):
                return run, state, {}
        turn_id = state.turn_id
        results = {}
        fresh = [call for call in calls if call.tool_call_id not in crossed]
        if fresh:
            # No sibling can start until the entire batch has crossed the
            # durable barrier, so one commit can publish every start in order.
            run = await self._commit_running(
                run,
                context,
                tuple(
                    draft
                    for call in fresh
                    for draft in self._tool_execution_start_drafts(call, turn_id, step_id)
                ),
            )

        async def execute(call):
            _, result = await self._capture_tool_execution(
                run, call, context, turn_id, step_id, state=state,
                definition=definitions[call.tool_call_id],
            )
            return call, result

        tasks = [asyncio.create_task(execute(call)) for call in fresh]
        try:
            for future in asyncio.as_completed(tasks):
                call, result = await future
                run = await self.runtime.get_run(run.run_id)
                if result is None or run.state in TERMINAL_RUN_STATES:
                    continue
                # Publish ordinary successes immediately, without waiting for a
                # slow sibling. Decisions that can suspend the Run wait until
                # every execution has drained and its receipt is durable.
                if (
                    result.error is None
                    and not result.metadata.get("delegation_interactions")
                    and not result.metadata.get("delegation_deferred_until")
                    and not result.metadata.get("followup_user_message")
                ):
                    self._apply_tool_expansion(call, result)
                    run, result = await self._commit_tool_result(
                        run,
                        call,
                        result,
                        context,
                        turn_id,
                        step_id=step_id,
                        expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED},
                    )
                    results[call.tool_call_id] = result
                    state = state.model_copy(
                        update={
                            "messages": (
                                *state.messages,
                                self._tool_result_message(result),
                            ),
                            "pending_questionnaire_completed": (
                                state.pending_questionnaire_completed
                                or self._validated_questionnaire_result(call, result)
                            ),
                            "expanded_tool_names": self.tool_selection_policy.expanded_tools(
                                run.run_id
                            ),
                        }
                    )
                else:
                    run = await self._commit_running(
                        run,
                        context,
                        (
                            EventDraft(
                                type="tool.call.received",
                                turn_id=turn_id,
                                step_id=step_id,
                                data=ToolEventData(
                                    tool_call_id=call.tool_call_id,
                                    tool_name=call.tool_name,
                                    operation_id=call.operation_id,
                                    idempotency_key=call.idempotency_key,
                                    state="received",
                                    execution_result=result.model_dump(mode="json"),
                                ),
                            ),
                        ),
                        expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED},
                    )
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            run = await self.runtime.get_run(run.run_id)
            if run.state in TERMINAL_RUN_STATES:
                await self._release_run_resources(run.run_id)
            elif run.state in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                for call, task in zip(fresh, tasks, strict=True):
                    if task.cancelled():
                        run = await self._record_cancelled_execution(
                            run, call, context, turn_id, step_id
                        )
        return run, state, results

    async def _start_tool_execution(
        self, run, call, context, turn_id, step_id, *, authorization_drafts=()
    ) -> RunSnapshot:
        return await self._commit_running(
            run,
            context,
            (*authorization_drafts, *self._tool_execution_start_drafts(call, turn_id, step_id)),
        )

    @staticmethod
    def _tool_execution_start_drafts(call, turn_id, step_id) -> tuple[EventDraft, ...]:
        return tuple(
            EventDraft(
                type=event_type,
                turn_id=turn_id,
                step_id=step_id,
                data=ToolEventData(
                    tool_call_id=call.tool_call_id,
                    tool_name=call.tool_name,
                    state=state,
                    operation_id=call.operation_id,
                    idempotency_key=call.idempotency_key,
                ),
            )
            for event_type, state in (
                ("tool.call.dispatching", "dispatching"),
                ("tool.call.started", "running"),
            )
        )

    async def _unresolved_tool_effects(self, run):
        from sagents.v2.agent.autonomous_recovery import unresolved_effects

        store = self.runtime.session_store
        reads = _ACTIVE_DRIVE_READS.get()
        if reads is None or reads.store is not store or reads.run_id != run.run_id:
            return unresolved_effects(await store.read_events(run.run_id))
        after = reads.resolved_effects_through
        if after > run.last_run_sequence:
            # A recovered snapshot can predate an earlier read.
            reads.resolved_effects_through = 0
            after = 0
        events = await store.read_events(run.run_id, after_sequence=after)
        if after and any(event.type == "tool.call.unknown" for event in events):
            # A new unknown outcome can refer to a proposal from an older step.
            events = await store.read_events(run.run_id)
        pending = unresolved_effects(events)
        if not pending and events:
            reads.resolved_effects_through = max(after, events[-1].run_sequence)
        return pending

    async def _guard_unresolved_effect(
        self,
        run: RunSnapshot,
        call: ToolCall,
        context: RequestContext,
        turn_id: str,
        step_id: str | None,
        state: AgentLoopCheckpointState | None,
        definition: ToolDefinition,
        *,
        authorization_drafts: tuple[EventDraft, ...] = (),
    ) -> tuple[RunSnapshot, ToolExecutionResult | None] | None:
        if definition.side_effect_level in {SideEffectLevel.NONE, SideEffectLevel.READ}:
            return None
        command = await _driving_command(self.runtime.session_store, run.run_id)
        if not command.config.autonomous_error_recovery:
            return None
        pending = await self._unresolved_tool_effects(run)
        if not pending:
            return None
        if authorization_drafts:
            run = await self._commit_running(run, context, authorization_drafts)
        for proposal, unknown in pending:
            if (
                proposal
                and proposal.tool_name == call.tool_name
                and proposal.arguments == call.arguments
                and definition.supports_reconciliation
            ):
                original = call.model_copy(
                    update={
                        "operation_id": unknown.operation_id,
                        "idempotency_key": unknown.idempotency_key
                        or call.idempotency_key,
                    }
                )
                return await self._reconcile_or_suspend_tool(
                    run,
                    original,
                    context,
                    turn_id,
                    step_id,
                    state,
                    unknown.error
                    or RuntimeErrorInfo(
                        code="tool.outcome_unknown",
                        category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                        message="Tool outcome is unknown",
                    ),
                    definition=definition,
                    reconcile_identity=original.model_copy(
                        update={"tool_call_id": proposal.tool_call_id}
                    ),
                )
        error = RuntimeErrorInfo(
            code="tool.unresolved_effect_barrier",
            category=ErrorCategory.POLICY_DENIED,
            message="A prior write has an unverified outcome. Only read-only investigation or reconciliation is allowed; do not repeat or replace the write until it is settled.",
            safe_to_resume=True,
            metadata={
                "side_effect_state": "not_applied",
                "unresolved_operation_ids": [data.operation_id for _, data in pending],
            },
        )
        return await self._commit_tool_result(
            run,
            call,
            ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                error=error,
            ),
            context,
            turn_id,
            step_id=step_id,
        )

    async def _record_cancelled_execution(self, run, call, context, turn_id, step_id) -> RunSnapshot:
        return await self._record_tool_unknown(
            run,
            call,
            RuntimeErrorInfo(
                code="tool.cancelled_before_result",
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                message="tool execution was cancelled before a result was received",
                safe_to_resume=True,
                metadata={
                    "tool_name": call.tool_name,
                    "operation_id": call.operation_id,
                    "tool_result_received": False,
                },
            ),
            context,
            turn_id,
            step_id,
        )

    async def _capture_tool_execution(
        self, run, call, context, turn_id, step_id=None, state=None, *,
        definition: ToolDefinition,
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        observer = current_agent_observation(run.run_id)
        if observer is None:
            return await self._execute_tool_and_capture_result(
                run, call, context, turn_id, step_id, state, definition=definition,
            )
        return await observer._observe_tool_call(
            run, call, context, turn_id, step_id, state,
            body=partial(self._execute_tool_and_capture_result, definition=definition),
        )

    async def _execute_tool_and_capture_result(
        self, run, call, context, turn_id, step_id=None, state=None, *,
        definition: ToolDefinition,
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        observer = current_agent_observation(run.run_id)
        try:
            run, result = await self._execute_tool_with_control(
                run, call, context, definition=definition, state=state
            )
            if result is None and run.state in TERMINAL_RUN_STATES:
                # A confirmed cancellation owns the terminal state.
                return run, None
            if (
                not isinstance(result, ToolExecutionResult)
                or result.tool_call_id != call.tool_call_id
                or result.operation_id != call.operation_id
            ):
                raise SageV2Error(
                    RuntimeErrorInfo(
                        code="tool.invalid_result",
                        category=ErrorCategory.PROVIDER_PERMANENT,
                        message="The tool returned no valid result for the dispatched operation. Inspect its status or outputs before considering another execution.",
                        safe_to_resume=True,
                    )
                )
        except asyncio.CancelledError:
            # The durable started barrier is sufficient for crash recovery.
            # The batch owner drains every sibling before releasing resources.
            raise
        except SageV2Error as exc:
            if observer is not None:
                observer._log_tool_exception(exc, run, call, turn_id, step_id)
            localized = localize_error(exc.info, context.language)
            result = ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                content=(TextBlock(text=error_diagnostic_message(localized)),),
                error=localized,
            )
        except Exception as exc:
            if observer is not None:
                observer._log_tool_exception(exc, run, call, turn_id, step_id)
            localized = localize_error(
                RuntimeErrorInfo(
                    code="tool.provider_error",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message=exception_diagnostic_message(exc),
                    safe_to_resume=True,
                ),
                context.language,
            )
            result = ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                content=(TextBlock(text=error_diagnostic_message(localized)),),
                error=localized,
            )
        return run, result

    async def dispatch_tool_call(
        self, run, call, context, turn_id, step_id=None, state=None, *,
        definition: ToolDefinition | None = None,
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        return await self._dispatch_tool_call(
            run, call, context, turn_id, step_id, state, definition=definition,
        )

    async def _dispatch_tool_call(
        self, run, call, context, turn_id, step_id, state, *,
        definition: ToolDefinition | None = None,
        authorization_drafts: tuple[EventDraft, ...] = (),
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        """Cross the tool side-effect barrier and settle or reconcile its result.

        `dispatching` is committed before calling the provider. Once control
        crosses into ToolExecutor, a transport failure may mean the operation
        succeeded remotely; such failures become UNKNOWN, never an automatic
        retry.
        """

        # An uncommitted authorization is only passed for a single fresh call
        # in a new step. The durable start still precedes the external tool.
        previous = {}
        if not authorization_drafts:
            with measure_framework_phase("tool_dispatch_replay_lookup"):
                previous = await self._crossed_tool_calls(run, step_id)
        if call.tool_call_id in previous:
            # Reuse the original operation identity, including after process loss.
            call = previous[call.tool_call_id]
            receipt = await self._tool_execution_receipt(run, call)
            if receipt is None and await self._awaits_deferred_delegation(run, call):
                # Poll the same children through reconciliation; the wait itself
                # is durable, so there is no unknown side effect to record.
                return await self._reconcile_or_suspend_tool(
                    run, call, context, turn_id, step_id, state, RuntimeErrorInfo(
                        code="tool.delegation_wait_poll_failed",
                        category=ErrorCategory.PROVIDER_TRANSIENT,
                        message="Delegated children could not be polled after a deferred wait",
                        retryable=True,
                        safe_to_resume=True,
                    ),
                )
            if receipt is None:
                uncertainty = RuntimeErrorInfo(
                    code="tool.outcome_unknown_after_worker_restart",
                    category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                    message="Tool dispatch was recorded without a result; reconcile before continuing",
                    safe_to_resume=True,
                )
                run = await self._record_tool_unknown(
                    run, call, uncertainty, context, turn_id, step_id
                )
                return await self._reconcile_or_suspend_tool(
                    run, call, context, turn_id, step_id, state, uncertainty
                )
            result = receipt
        else:
            with measure_framework_phase("tool_dispatch_preflight_wall"):
                if definition is None:
                    definition = await self.tool_catalog.get_tool(call.tool_name, run_id=run.run_id)
                guarded = await self._guard_unresolved_effect(
                    run, call, context, turn_id, step_id, state, definition,
                    authorization_drafts=authorization_drafts,
                )
            if guarded is not None:
                return guarded
            with measure_framework_phase("tool_dispatch_commit_wall"):
                run = await self._start_tool_execution(
                    run, call, context, turn_id, step_id, authorization_drafts=authorization_drafts,
                )
            try:
                run, result = await self._capture_tool_execution(
                    run, call, context, turn_id, step_id, state=state,
                    definition=definition,
                )
            except asyncio.CancelledError:
                current = await self.runtime.get_run(run.run_id)
                if current.state in TERMINAL_RUN_STATES:
                    await self._release_run_resources(run.run_id)
                elif current.state in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                    await asyncio.shield(
                        self._record_cancelled_execution(
                            current, call, context, turn_id, step_id
                        )
                    )
                raise
            if result is None:
                await self._release_run_resources(run.run_id)
                return run, None
        run = await self.runtime.get_run(run.run_id)
        if run.state in TERMINAL_RUN_STATES:
            await self._release_run_resources(run.run_id)
            return run, None
        if result.error is not None:
            localized = localize_error(result.error, context.language)
            if await self._tool_failure_is_uncertain(run, call, localized, definition):
                uncertainty = self._as_uncertain_tool_error(localized)
                run = await self._record_tool_unknown(
                    run, call, uncertainty, context, turn_id, step_id
                )
                return await self._reconcile_or_suspend_tool(
                    run,
                    call,
                    context,
                    turn_id,
                    step_id,
                    state,
                    uncertainty,
                    definition=definition,
                )
            if self._unsafe_tool_runtime_error(localized):
                # An unsafe runtime/storage failure must never become ordinary
                # model feedback or be reclassified as a retryable Tool effect.
                result = result.model_copy(update={"error": localized})
                return await self._stop_for_unsafe_tool_error(
                    run, call, result, context, turn_id, step_id, state
                )
            # Content belongs to the Tool, including structured failure output.
            # Localization only owns the host/UI summary. The receipt marker
            # controls side-effect certainty, not whether content is retained.
            result = result.model_copy(update={"error": localized})
        self._apply_tool_expansion(call, result)
        if state is not None and result.metadata.get("delegation_deferred_until"):
            return await self._defer_delegation(run, call, state, result, context, step_id), None
        pending_delegations = result.metadata.get("delegation_interactions")
        if (
            state is not None
            and isinstance(pending_delegations, list)
            and pending_delegations
        ):
            pending_state = state.model_copy(
                update={
                    "pending_tool_call": call,
                    "pending_tool_phase": "delegation_interaction",
                    "pending_tool_step_id": step_id,
                    "pending_tool_result": result.model_dump(mode="json"),
                    "pending_child_interactions": tuple(pending_delegations),
                }
            )
            return (
                await self._suspend_for_delegated_interaction(
                    run,
                    pending_state,
                    call,
                    pending_delegations[0],
                    context,
                    step_id,
                ),
                None,
            )
        if run.state == RunState.SUSPEND_REQUESTED:
            run, result = await self._commit_tool_result(
                run,
                call,
                result,
                context,
                turn_id,
                step_id=step_id,
                declined=result.error is not None
                and result.error.code == "tool.cancelled_for_pause",
                expected_states={RunState.SUSPEND_REQUESTED},
            )
            assert state is not None
            run, followups = await self._persist_followup_user_messages(
                run, (result,), context, turn_id, step_id
            )
            paused_state = state.model_copy(
                update={
                    "messages": (
                        *state.messages,
                        self._tool_result_message(result),
                        *followups,
                    ),
                    "pending_tool_call": None,
                    "pending_tool_policy": None,
                    "pending_tool_phase": None,
                    "pending_tool_step_id": None,
                    "pending_tool_error": None,
                    "pending_tool_result": None,
                    "pending_child_interactions": (),
                    "pending_questionnaire_completed": (
                        state.pending_questionnaire_completed
                        or self._validated_questionnaire_result(call, result)
                    ),
                }
            )
            return await self._suspend_at_safe_point(run, paused_state, context), None
        run, result = await self._commit_tool_result(
            run, call, result, context, turn_id, step_id=step_id
        )
        return run, result

    async def _stop_for_unsafe_tool_error(
        self, run, call, result, context, turn_id, step_id, state
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        current = await self.runtime.get_run(run.run_id)
        if current.state in TERMINAL_RUN_STATES:
            await self._release_run_resources(run.run_id)
            return current, None
        run, _ = await self._commit_tool_result(
            current,
            call,
            result,
            context,
            turn_id,
            step_id=step_id,
            expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED},
        )
        if state is None:
            raise SageV2Error(result.error)
        return await self._fail(
            run, state, step_id, result.error, context
        ), None

    @staticmethod
    def _unsafe_tool_runtime_error(error: RuntimeErrorInfo) -> bool:
        """Only unrecoverable framework failures terminate a tool-owning Run."""
        return not error.safe_to_resume and error.category in {
            ErrorCategory.INTERNAL,
            ErrorCategory.CORRUPT_STATE,
            ErrorCategory.UNSUPPORTED_SCHEMA,
            ErrorCategory.CONFLICT,
            ErrorCategory.RESOURCE_LOST,
        }

    async def _tool_failure_is_uncertain(
        self, run, call, error: RuntimeErrorInfo, definition: ToolDefinition | None
    ) -> bool:
        """Classify post-dispatch failures without assuming a write was rolled back."""

        if self._unsafe_tool_runtime_error(error):
            return False
        # Explicit uncertainty outranks a mere receipt: receiving a report of
        # an unknown outcome is not confirmation that a write did not apply.
        if (
            error.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
            or error.metadata.get("side_effect_state") == "unknown"
        ):
            return True
        # A protocol-level tool error is an authoritative response, not a lost
        # response. The remote side confirmed that the operation failed, so a
        # write must not be escalated to an unknown-side-effect suspension.
        if error.metadata.get("tool_result_received") is True:
            return False
        # A local supervisor confirms the process was reaped. Its partial files
        # remain inspectable; report the interruption instead of replaying it or
        # suspending the entire Agent for an unknown execution outcome.
        if (error.category == ErrorCategory.RESOURCE_LOST
                and error.metadata.get("process_settled") is True):
            return False
        if error.metadata.get("side_effect_state") == "not_applied":
            return False
        # Receipts restored after an interruption may lack an in-memory definition.
        if definition is None:
            definition = await self.tool_catalog.get_tool(call.tool_name, run_id=run.run_id)
        return definition.side_effect_level in {
            SideEffectLevel.WRITE,
            SideEffectLevel.REVERSIBLE,
            SideEffectLevel.IRREVERSIBLE,
        }

    @staticmethod
    def _as_uncertain_tool_error(error: RuntimeErrorInfo) -> RuntimeErrorInfo:
        if error.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT:
            return error
        return error.model_copy(
            update={
                "category": ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                "retryable": False,
                "metadata": {
                    **error.metadata,
                    "original_category": error.category.value,
                },
            }
        )

    async def _resume_delegated_tool(self, run, state, decision, payload, context) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        if self.delegated_run_controller is None:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="agent.delegation_controller_missing",
                    category=ErrorCategory.INTERNAL,
                    message="delegated interaction controller is unavailable",
                )
            )
        pending = list(state.pending_child_interactions)
        if not pending or state.pending_tool_result is None:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="agent.delegation_checkpoint_invalid",
                    category=ErrorCategory.CORRUPT_STATE,
                    message="delegated interaction checkpoint is incomplete",
                )
            )
        current = pending.pop(0)
        child_run_id = str(current.get("child_run_id") or "")
        child_result = await self.delegated_run_controller.resolve_interaction(
            child_run_id,
            decision=decision,
            payload=payload,
            context=context,
        )
        tool_result = ToolExecutionResult.model_validate(state.pending_tool_result)
        content = []
        for block in tool_result.content:
            if not isinstance(block, JsonBlock) or not isinstance(block.value, dict):
                content.append(block)
                continue
            value = dict(block.value)
            values = []
            for item in value.get("results") or ():
                if isinstance(item, dict) and item.get("child_run_id") == child_run_id:
                    values.append(child_result.model_dump(mode="json"))
                else:
                    values.append(item)
            value["results"] = values
            content.append(JsonBlock(value=value))
        tool_result = tool_result.model_copy(
            update={
                "content": tuple(content),
                "metadata": {
                    **tool_result.metadata,
                    "delegation_interactions": [],
                },
            }
        )
        if child_result.outcome == RunState.SUSPENDED:
            next_interaction = await self.delegated_run_controller.pending_interaction(
                child_run_id
            )
            if next_interaction is not None:
                pending.insert(
                    0,
                    {
                        "agent_id": child_result.agent_id,
                        "child_run_id": child_run_id,
                        "interaction": next_interaction,
                    },
                )
        if pending:
            pending_state = state.model_copy(
                update={
                    "pending_tool_result": tool_result.model_dump(mode="json"),
                    "pending_child_interactions": tuple(pending),
                }
            )
            return (
                await self._suspend_for_delegated_interaction(
                    run,
                    pending_state,
                    state.pending_tool_call,
                    pending[0],
                    context,
                    state.pending_tool_step_id,
                ),
                None,
            )
        run, tool_result = await self._commit_tool_result(
            run,
            state.pending_tool_call,
            tool_result,
            context,
            state.turn_id,
            step_id=state.pending_tool_step_id,
        )
        return run, tool_result

    async def _suspend_for_delegated_interaction(
        self, run, state, call, pending, context, step_id
    ) -> RunSnapshot:
        raw = pending.get("interaction") if isinstance(pending, dict) else None
        child = InteractionRequest.model_validate(raw)
        interaction_id = new_id("interaction")
        checkpoint, suspension = await self._checkpoint_records(
            run,
            state,
            context,
            reason=SuspensionReason.INPUT_REQUIRED,
            interaction_id=interaction_id,
        )
        interaction = InteractionRequest(
            interaction_id=interaction_id,
            run_id=run.run_id,
            turn_id=state.turn_id,
            step_id=step_id,
            interaction_type=child.interaction_type,
            blocking_scope=BlockingScope.RUN,
            allowed_decisions=child.allowed_decisions,
            eligible_principal_ids=(context.actor.principal_id,),
            payload={
                **child.payload,
                "delegated": True,
                "child_run_id": pending.get("child_run_id"),
                "child_interaction_id": child.interaction_id,
                "tool_name": call.tool_name,
            },
            requested_at=self.clock(),
        )
        return await self.runtime.commit_suspension(
            run_id=run.run_id,
            expected_revision=run.revision,
            checkpoint=checkpoint,
            suspension=suspension,
            interaction=interaction,
            context=context,
            idempotency_key=f"delegation-suspend:{interaction_id}",
        )

    async def _record_tool_unknown(self, run, call, error, context, turn_id, step_id) -> RunSnapshot:
        return await self._commit_running(
            run,
            context,
            (
                EventDraft(
                    type="tool.call.unknown",
                    turn_id=turn_id,
                    step_id=step_id,
                    data=ToolEventData(
                        tool_call_id=call.tool_call_id,
                        tool_name=call.tool_name,
                        state="unknown",
                        operation_id=call.operation_id,
                        idempotency_key=call.idempotency_key,
                        error=error,
                    ),
                ),
            ),
            expected_states={RunState.RUNNING, RunState.SUSPEND_REQUESTED},
        )

    async def _reconcile_or_suspend_tool(
        self,
        run,
        call,
        context,
        turn_id,
        step_id,
        state,
        uncertainty,
        *,
        definition: ToolDefinition | None = None,
        reconcile_identity: ToolCall | None = None,
    ) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        """Resolve an uncertain side effect without executing the call again."""

        if definition is None:
            definition = await self.tool_catalog.get_tool(call.tool_name, run_id=run.run_id)
        command = await self.runtime.session_store.get_start_command(run.run_id)
        autonomous = command.config.autonomous_error_recovery
        if definition.supports_reconciliation:
            run = await self._commit_running(
                run,
                context,
                (
                    EventDraft(
                        type="tool.call.reconciling",
                        turn_id=turn_id,
                        step_id=step_id,
                        data=ToolEventData(
                            tool_call_id=call.tool_call_id,
                            tool_name=call.tool_name,
                            state="reconciling",
                            operation_id=call.operation_id,
                            idempotency_key=call.idempotency_key,
                        ),
                    ),
                ),
            )
            try:
                reconcile_call = getattr(self.tool_executor, "reconcile_call", None)
                reconciled = (
                    await cast(
                        Callable[..., Awaitable[ReconcileResult]], reconcile_call
                    )(reconcile_identity or call, context)
                    if callable(reconcile_call)
                    else await self.tool_executor.reconcile(call.operation_id, context)
                )
                if (
                    not isinstance(reconciled, ReconcileResult)
                    or reconciled.operation_id != call.operation_id
                    or (
                        reconciled.result is not None
                        and reconciled.result.operation_id != call.operation_id
                    )
                ):
                    raise ValueError(
                        "Reconciliation did not identify the original operation"
                    )
            except Exception as exc:
                if isinstance(exc, SageV2Error) and self._unsafe_tool_runtime_error(
                    exc.info
                ):
                    return await self._stop_for_unsafe_tool_error(
                        run,
                        call,
                        ToolExecutionResult(
                            tool_call_id=call.tool_call_id,
                            operation_id=call.operation_id,
                            error=exc.info,
                        ),
                        context,
                        turn_id,
                        step_id,
                        state,
                    )
                reconciled = ReconcileResult(
                    operation_id=call.operation_id,
                    state=ReconcileState.UNKNOWN,
                    error=RuntimeErrorInfo(
                        code="tool.reconcile_failed",
                        category=ErrorCategory.PROVIDER_TRANSIENT,
                        message=str(exc),
                        retryable=True,
                        safe_to_resume=True,
                    ),
                )
            fatal_error = (
                reconciled.result.error
                if reconciled.result and reconciled.result.error
                else reconciled.error
            )
            if fatal_error is not None and self._unsafe_tool_runtime_error(fatal_error):
                return await self._stop_for_unsafe_tool_error(
                    run,
                    call,
                    ToolExecutionResult(
                        tool_call_id=call.tool_call_id,
                        operation_id=call.operation_id,
                        error=fatal_error,
                    ),
                    context,
                    turn_id,
                    step_id,
                    state,
                )
            if reconciled.state == ReconcileState.SUCCEEDED and reconciled.result:
                if state is not None and reconciled.result.metadata.get("delegation_deferred_until"):
                    return await self._defer_delegation(
                        await self.runtime.get_run(run.run_id), call, state, reconciled.result, context, step_id
                    ), None
                pending = reconciled.result.metadata.get("delegation_interactions")
                if state is not None and isinstance(pending, list) and pending:
                    pending_state = state.model_copy(
                        update={
                            "pending_tool_call": call,
                            "pending_tool_phase": "delegation_interaction",
                            "pending_tool_step_id": step_id,
                            "pending_tool_result": reconciled.result.model_dump(
                                mode="json"
                            ),
                            "pending_child_interactions": tuple(pending),
                        }
                    )
                    return (
                        await self._suspend_for_delegated_interaction(
                            await self.runtime.get_run(run.run_id),
                            pending_state,
                            call,
                            pending[0],
                            context,
                            step_id,
                        ),
                        None,
                    )
                run, result = await self._commit_tool_result(
                    await self.runtime.get_run(run.run_id),
                    call,
                    reconciled.result.model_copy(
                        update={
                            "tool_call_id": call.tool_call_id,
                            "operation_id": call.operation_id,
                        }
                    ),
                    context,
                    turn_id,
                    step_id=step_id,
                    event_type_override="tool.call.reconciled",
                )
                return run, result
            if reconciled.state == ReconcileState.FAILED:
                result = reconciled.result or ToolExecutionResult(
                    tool_call_id=call.tool_call_id,
                    operation_id=call.operation_id,
                    error=reconciled.error
                    or RuntimeErrorInfo(
                        code="tool.reconciled_failed",
                        category=ErrorCategory.PROVIDER_PERMANENT,
                        message="tool provider confirmed that the operation failed",
                        safe_to_resume=True,
                    ),
                )
                run, result = await self._commit_tool_result(
                    run,
                    call,
                    result.model_copy(
                        update={
                            "tool_call_id": call.tool_call_id,
                            "operation_id": call.operation_id,
                        }
                    ),
                    context,
                    turn_id,
                    step_id=step_id,
                    event_type_override="tool.call.reconciled",
                )
                return run, result
        if autonomous and definition.side_effect_level in {
            SideEffectLevel.NONE,
            SideEffectLevel.READ,
        }:
            result = ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                error=uncertainty.model_copy(
                    update={
                        "category": ErrorCategory.PROVIDER_TRANSIENT,
                        "safe_to_resume": True,
                        "metadata": {
                            **uncertainty.metadata,
                            "side_effect_state": "not_applied",
                        },
                    }
                ),
            )
            return await self._commit_tool_result(
                run,
                call,
                result,
                context,
                turn_id,
                step_id=step_id,
                event_type_override="tool.call.reconciled",
            )
        if autonomous or definition.resume_strategy == ResumeStrategy.AGENT_RECOVERY:
            # A missing response is a failed invocation, not evidence that the
            # remote operation failed. Preserve that distinction in the durable
            # result and model-visible text; never replay the write here.
            guidance = (
                "Tool invocation failed; the remote execution outcome is unknown. "
                "Continue recovery autonomously. Before retrying this operation, "
                "use available status/query tools or inspect existing outputs to "
                "determine whether it already completed. Reuse completed outputs; "
                "wait for pending work. Retry only after confirming it did not "
                "apply, or that repetition is safe/idempotent. If status cannot be "
                "determined, use another safe recovery approach; do not blindly "
                "repeat a write or claim success. A transport error alone does "
                "not require user confirmation."
            )
            if autonomous:
                guidance = (
                    "The write outcome remains unknown. Investigate with read-only tools. "
                    + (
                        "Re-proposing this exact operation invokes provider reconciliation, not a new write. "
                        if definition.supports_reconciliation
                        else "This provider has no reconciliation API; do not re-propose the write. "
                    )
                    + "Other mutations remain blocked until the original operation is settled. "
                    "Do not ask the user to guess whether it succeeded. If it cannot be verified, "
                    "report the known results and unresolved outcome without claiming completion."
                )
            error = uncertainty.model_copy(update={
                "safe_to_resume": True,
                "retryable": False,
                "metadata": {
                    **uncertainty.metadata,
                    "execution_outcome": "unknown",
                    "recovery_action": "check_status_before_retry",
                    "tool_name": call.tool_name,
                    "operation_id": call.operation_id,
                    "idempotency_key": call.idempotency_key,
                    "arguments": call.arguments,
                },
            })
            result = ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                error=error,
                content=(TextBlock(text=(
                    f"{error_diagnostic_message(error)}\n\n{guidance}\n"
                    "Recovery context: " + json.dumps(error.metadata, ensure_ascii=False, default=str)
                )),),
                metadata={"execution_outcome": "unknown", "recovery_action": "check_status_before_retry"},
            )
            return await self._commit_tool_result(
                await self.runtime.get_run(run.run_id), call, result, context,
                turn_id, step_id=step_id,
            )
        if state is None:
            raise SageV2Error(uncertainty)
        return (
            await self._suspend_for_tool_uncertainty(
                run, state, call, uncertainty, context, step_id, definition
            ),
            None,
        )

    async def _defer_delegation(self, run, call, state, result, context, step_id) -> RunSnapshot:
        from datetime import datetime

        due = datetime.fromisoformat(result.metadata["delegation_deferred_until"])
        state = state.model_copy(update={
            "automatic_resume_at": due, "automatic_resume_reason": "delegation.wait",
        })
        return await self._commit_running(
            run, context, (
                EventDraft(
                    type="tool.call.received", turn_id=state.turn_id, step_id=step_id,
                    data=ToolEventData(
                        tool_call_id=call.tool_call_id, tool_name=call.tool_name,
                        operation_id=call.operation_id, idempotency_key=call.idempotency_key,
                        state="received", execution_result=result.model_dump(mode="json"),
                    ),
                ),
                EventDraft(
                    type="step.retry_scheduled", turn_id=state.turn_id, step_id=step_id,
                    data=StepEventData(state="delegation_wait", retry_at=due),
                ),
            ), recovery_state=state,
        )

    async def _resume_uncertain_tool(self, run, state, decision, payload, context) -> tuple[RunSnapshot, ToolExecutionResult | None]:
        call = state.pending_tool_call
        assert call is not None
        step_id = state.pending_tool_step_id
        if decision == "reconcile":
            uncertainty = RuntimeErrorInfo.model_validate(
                state.pending_tool_error
                or {
                    "code": "tool.outcome_unknown",
                    "category": ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                    "message": "tool outcome remains unknown",
                    "safe_to_resume": True,
                }
            )
            return await self._reconcile_or_suspend_tool(
                run,
                call,
                context,
                state.turn_id,
                step_id,
                state,
                uncertainty,
            )
        if decision == "confirm_succeeded":
            result = ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                content=(
                    TextBlock(
                        text=str(
                            payload.get(
                                "result_text",
                                "operation manually confirmed as succeeded",
                            )
                        )
                    ),
                ),
                metadata={"manually_confirmed": True},
            )
            run, result = await self._commit_tool_result(
                run,
                call,
                result,
                context,
                state.turn_id,
                step_id=step_id,
                event_type_override="tool.call.reconciled",
            )
            return run, result
        error = RuntimeErrorInfo(
            code="tool.outcome_manually_failed",
            category=(
                ErrorCategory.CANCELLED
                if decision == "cancel"
                else ErrorCategory.UNCERTAIN_SIDE_EFFECT
            ),
            message=f"unknown tool outcome resolved with {decision}",
            safe_to_resume=True,
        )
        result = ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=(TextBlock(text=error.message),),
            error=error,
            metadata={"manually_confirmed": True},
        )
        run, result = await self._commit_tool_result(
            run,
            call,
            result,
            context,
            state.turn_id,
            step_id=step_id,
            declined=decision == "cancel",
            event_type_override=(
                None if decision == "cancel" else "tool.call.reconciled"
            ),
        )
        return run, result

    async def _commit_tool_result(
        self,
        run,
        call,
        result,
        context,
        turn_id,
        step_id=None,
        declined=False,
        event_type_override=None,
        expected_states=None,
    ) -> tuple[RunSnapshot, ToolExecutionResult]:
        """Commit and return the same normalized result used by the model ledger."""

        with measure_framework_phase("tool_result_settlement_wall"):
            if result.error is not None:
                localized = localize_error(result.error, context.language)
                content = result.content
                if not content:
                    content = (TextBlock(text=error_diagnostic_message(localized)),)
                elif (
                    result.metadata.get("tool_result_received") is not True
                    and isinstance(content[0], TextBlock)
                    and content[0].text == result.error.message
                ):
                    # Recover details from generated summaries (also on resume),
                    # preserving additional provider/user feedback blocks.
                    content = (
                        content[0].model_copy(
                            update={"text": error_diagnostic_message(localized)}
                        ),
                        *content[1:],
                    )
                result = result.model_copy(
                    update={
                        "error": localized,
                        "content": content,
                    }
                )

            if self.tool_result_processor is not None:
                try:
                    processed = await self.tool_result_processor.process(
                        result,
                        call=call,
                        context=context,
                        runtime=self.tool_result_runtime,
                    )
                    if (
                        not isinstance(processed, ToolExecutionResult)
                        or processed.tool_call_id != result.tool_call_id
                        or processed.operation_id != result.operation_id
                        or processed.error != result.error
                    ):
                        raise ValueError(
                            "Tool result processor changed the execution identity or result contract"
                        )
                    result = processed
                except Exception as exc:
                    if isinstance(exc, SageV2Error) and self._unsafe_tool_runtime_error(
                        exc.info
                    ):
                        raise
                    result = result.model_copy(
                        update={
                            "content": (
                                *result.content,
                                TextBlock(
                                    text=(
                                        "The tool execution result is preserved, but result post-processing failed. "
                                        "Use the original result or inspect its outputs; do not repeat the operation just to format its result."
                                    )
                                ),
                            ),
                            "metadata": {
                                **result.metadata,
                                "result_processing_error": type(exc).__name__,
                            },
                        }
                    )

            if result.error is not None:
                command = await self.runtime.session_store.get_start_command(run.run_id)
                if command.config.autonomous_error_recovery:
                    from sagents.v2.agent.autonomous_recovery import with_recovery_feedback

                    result = with_recovery_feedback(result)

            item_id = new_id("item")
            status = (
                ItemStatus.DECLINED
                if declined
                else ItemStatus.FAILED
                if result.error is not None
                else ItemStatus.COMPLETED
            )
            item = self._item(
                item_id,
                run.run_id,
                turn_id,
                step_id,
                ToolResultItemData(
                    tool_call_id=call.tool_call_id,
                    content=result.content,
                    error=result.error,
                    metadata={
                        key: value
                        for key, value in result.metadata.items()
                        if key != "followup_user_message"
                    },
                ),
                status=status,
            )
            event_type = event_type_override or (
                "tool.call.cancelled"
                if declined
                else "tool.call.failed"
                if result.error is not None
                else "tool.call.succeeded"
            )
            run = await self._commit_running(
                run,
                context,
                (
                    EventDraft(
                        type=event_type,
                        turn_id=turn_id,
                        step_id=step_id,
                        data=ToolEventData(
                            tool_call_id=call.tool_call_id,
                            tool_name=call.tool_name,
                            state=status.value,
                            operation_id=call.operation_id,
                            idempotency_key=call.idempotency_key,
                            result_item_id=item_id,
                            error=result.error,
                        ),
                    ),
                    EventDraft(
                        type="item.completed",
                        turn_id=turn_id,
                        step_id=step_id,
                        item_id=item_id,
                        data=ItemEventData(operation="completed", item=item),
                    ),
                    *self._followup_user_message_drafts(run, (result,), turn_id, step_id),
                ),
                expected_states=expected_states,
            )
            return run, result

    async def _suspend_for_tool_uncertainty(
        self,
        run,
        state,
        call,
        error,
        context,
        step_id,
        definition=None,
        *,
        supports_reconciliation: bool | None = None,
    ) -> RunSnapshot:
        """Require explicit reconciliation when a Tool outcome is unknowable."""

        can_reconcile = (
            bool(definition.supports_reconciliation)
            if supports_reconciliation is None and definition is not None
            else bool(supports_reconciliation)
        )
        interaction_id = new_id("interaction")
        pending_state = state.model_copy(
            update={
                "pending_tool_call": call,
                "pending_tool_phase": "reconciliation",
                "pending_tool_step_id": step_id,
                "pending_tool_error": error.model_dump(mode="json"),
            }
        )
        checkpoint, suspension = await self._checkpoint_records(
            run,
            pending_state,
            context,
            reason=SuspensionReason.POLICY_HOLD,
            interaction_id=interaction_id,
        )
        decisions = ["confirm_succeeded", "mark_failed", "cancel"]
        if can_reconcile:
            decisions.insert(0, "reconcile")
        interaction = InteractionRequest(
            interaction_id=interaction_id,
            run_id=run.run_id,
            turn_id=state.turn_id,
            step_id=step_id,
            interaction_type=InteractionType.APPROVAL,
            blocking_scope=BlockingScope.RUN,
            allowed_decisions=tuple(decisions),
            eligible_principal_ids=(context.actor.principal_id,),
            payload={
                **recovery_payload(
                    "recovery.uncertain_tool",
                    context.language,
                    reason_code="tool_outcome_unknown",
                ),
                "reason": "tool_outcome_unknown",
                "tool_name": call.tool_name,
                "arguments": call.arguments,
                "side_effect_level": (
                    definition.side_effect_level.value
                    if definition is not None
                    else None
                ),
                "operation_id": call.operation_id,
                "idempotency_key": call.idempotency_key,
                "supports_reconciliation": can_reconcile,
                "error_code": error.code,
            },
            requested_at=self.clock(),
        )
        return await self.runtime.commit_suspension(
            run_id=run.run_id,
            expected_revision=run.revision,
            checkpoint=checkpoint,
            suspension=suspension,
            interaction=interaction,
            context=context,
            idempotency_key=f"uncertain-tool-suspend:{interaction_id}",
        )

    async def _suspend_for_tool_approval(self, run, state, policy, context, step_id) -> RunSnapshot:
        """Checkpoint before dispatch so approval cannot race the side effect."""

        interaction_id = new_id("interaction")
        checkpoint, suspension = await self._checkpoint_records(
            run,
            state,
            context,
            reason=SuspensionReason.APPROVAL_REQUIRED,
            interaction_id=interaction_id,
        )
        payload = dict(policy.interaction_payload)
        diagnostic_risk = payload.get("risk_reason")
        if payload.get("risk_category") == "plan_approval":
            payload.pop("risk_reason", None)
        elif diagnostic_risk:
            payload["diagnostic_risk_reason"] = diagnostic_risk
            payload["risk_reason"] = tr("approval.risk", context.language)
        tool_name = str(payload.get("tool_name") or state.pending_tool_call.tool_name)
        payload.update(
            {
                "title": tr("approval.title", context.language),
                "prompt": tr("approval.tool_prompt", context.language, tool=tool_name),
                "guidance": tr("approval.guidance", context.language),
                "language": normalize_language(context.language),
            }
        )
        interaction = InteractionRequest(
            interaction_id=interaction_id,
            run_id=run.run_id,
            turn_id=state.turn_id,
            step_id=step_id,
            interaction_type=InteractionType.APPROVAL,
            blocking_scope=BlockingScope.RUN,
            allowed_decisions=policy.allowed_decisions,
            eligible_principal_ids=(context.actor.principal_id,),
            payload=payload,
            requested_at=self.clock(),
        )
        run = await self._commit_running(
            run,
            context,
            (
                EventDraft(
                    type="tool.call.awaiting_approval",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    data=ToolEventData(
                        tool_call_id=state.pending_tool_call.tool_call_id,
                        tool_name=state.pending_tool_call.tool_name,
                        state="awaiting_approval",
                        operation_id=state.pending_tool_call.operation_id,
                        idempotency_key=state.pending_tool_call.idempotency_key,
                    ),
                ),
            ),
        )
        return await self.runtime.commit_suspension(
            run_id=run.run_id,
            expected_revision=run.revision,
            checkpoint=checkpoint.model_copy(
                update={
                    "run_sequence": run.last_run_sequence,
                    "session_revision": (
                        await self.runtime.session_store.get_session(run.session_id)
                    ).revision,
                }
            ),
            suspension=suspension,
            interaction=interaction,
            context=context,
            idempotency_key=f"approval-suspend:{interaction_id}",
        )

    async def _suspend_for_continuation_interaction(
        self, run, state, decision, context, step_id
    ) -> RunSnapshot:
        interaction_id = new_id("interaction")
        reset_budget = bool(decision.interaction.payload.get("reset_step_budget"))
        preserve_budget = bool(decision.interaction.payload.get("preserve_step_budget"))
        next_step = (
            1
            if reset_budget
            else state.step_number
            if preserve_budget
            else state.step_number + 1
        )
        checkpoint, suspension = await self._checkpoint_records(
            run,
            state.model_copy(update={"step_number": next_step}),
            context,
            reason=SuspensionReason.INPUT_REQUIRED,
            interaction_id=interaction_id,
        )
        draft = decision.interaction
        assert draft is not None
        interaction = InteractionRequest(
            interaction_id=interaction_id,
            run_id=run.run_id,
            turn_id=state.turn_id,
            step_id=step_id,
            interaction_type=InteractionType.USER_INPUT,
            allowed_decisions=draft.allowed_decisions,
            eligible_principal_ids=(context.actor.principal_id,),
            payload=draft.payload,
            requested_at=self.clock(),
        )
        return await self.runtime.commit_suspension(
            run_id=run.run_id,
            expected_revision=run.revision,
            checkpoint=checkpoint,
            suspension=suspension,
            interaction=interaction,
            context=context,
            idempotency_key=f"continuation-suspend:{interaction_id}",
        )

    async def _suspend_at_safe_point(self, run, state, context) -> RunSnapshot:
        return await self.commit_safe_point_suspension(run, state, context)

    async def commit_safe_point_suspension(self, run, state, context) -> RunSnapshot:
        """Commit a manual-pause checkpoint between externally visible actions."""

        checkpoint, suspension = await self._checkpoint_records(
            run, state, context, reason=SuspensionReason.MANUAL_PAUSE
        )
        return await self.runtime.commit_suspension(
            run_id=run.run_id,
            expected_revision=run.revision,
            checkpoint=checkpoint,
            suspension=suspension,
            context=context,
            idempotency_key=f"manual-suspend:{suspension.suspension_id}",
        )

    async def _checkpoint_records(self, run, state, context, *, reason, interaction_id=None) -> tuple[Checkpoint, Suspension]:
        """Build matching Checkpoint/Suspension records for one atomic commit."""

        if self._checkpoint_skills and self.skill_loader is not None:
            state = state.model_copy(
                update={
                    "skill_state": await self.skill_loader.snapshot_run(run.run_id),
                }
            )
        checkpoint_id = new_id("checkpoint")
        checkpoint_state = await self._checkpoint_history.encode(
            run.session_id, state.model_copy(update={"execution_checkpoint": False}), context,
            ledger_digest=self._ledger_digest(state.messages),
        )
        checkpoint = Checkpoint(
            checkpoint_id=checkpoint_id,
            checkpoint_codec_version=AgentLoopCheckpointCodec.version,
            session_id=run.session_id,
            run_id=run.run_id,
            run_sequence=run.last_run_sequence,
            session_revision=run.accepted_session_revision,
            state=checkpoint_state,
            resolved_spec_hash=run.resolved_spec_hash,
            created_at=self.clock(),
        )
        suspension = Suspension(
            suspension_id=new_id("suspension"),
            run_id=run.run_id,
            reason=reason,
            blocking_scope="run",
            checkpoint_id=checkpoint_id,
            checkpoint_sequence=run.last_run_sequence,
            interaction_id=interaction_id,
            resume_policy=(
                "after_interaction_resolution"
                if interaction_id is not None
                else "explicit_resume"
            ),
            requested_at=self.clock(),
        )
        return checkpoint, suspension

    @staticmethod
    def _continuation_drafts(decision, turn_id, step_id) -> tuple[EventDraft, ...]:
        drafts = [
            EventDraft(
                type="continuation.decided",
                turn_id=turn_id,
                step_id=step_id,
                data=ContinuationEventData(
                    action=decision.action.value,
                    reason_code=decision.reason_code,
                    reason=decision.reason,
                    decision_hash=decision.stable_hash(),
                    next_agent=decision.next_agent,
                    details=decision.metadata,
                ),
            )
        ]
        if (
            decision.usage.input_tokens
            or decision.usage.output_tokens
            or decision.usage.cost is not None
        ):
            drafts.append(
                EventDraft(
                    type="usage.recorded",
                    turn_id=turn_id,
                    step_id=step_id,
                    data=UsageEventData(usage=decision.usage),
                )
            )
        return tuple(drafts)

    @staticmethod
    def _context_for_command(context: RequestContext, command) -> RequestContext:
        # Keep UI/Tool localization separate from the bilingual prompt policy.
        language = normalize_language(
            str(command.config.metadata.get("response_language") or "en")
        )
        if context.language == language:
            return context
        return context.model_copy(update={"language": language})

    @staticmethod
    def _request_characters(messages) -> int:
        # Match the legacy json.dumps(list) character count without building
        # a second copy of the entire provider request.
        return sum(len(json.dumps(message.model_dump(mode="json"))) + 2 for message in messages) or 2

    @staticmethod
    def _ledger_digest(messages) -> str:
        """Hash the existing canonical JSON format one message at a time."""
        return (_ACTIVE_LEDGER_DIGEST.get() or _LedgerDigest()).calculate(tuple(messages))

    @staticmethod
    def _interaction_input_items(
        payload,
        *,
        interaction_id: str,
        decision: str,
    ) -> tuple[InputItem, ...]:
        """Normalize a user-input resolution into ordinary canonical messages."""

        raw_items = payload.get("input", ())
        if isinstance(raw_items, dict):
            raw_items = (raw_items,)
        items = tuple(InputItem.model_validate(value) for value in raw_items)
        if not items:
            text = payload.get("text") or payload.get("guidance")
            if isinstance(text, str) and text.strip():
                items = (
                    InputItem(role="user", content=(TextBlock(text=text.strip()),)),
                )
        if decision in {"submit", "change_direction"} and not items:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="interaction.input_required",
                    category=ErrorCategory.VALIDATION,
                    message=(f"{decision} requires payload.text, guidance, or input"),
                    safe_to_resume=True,
                )
            )
        normalized = []
        for item in items:
            if item.role != "user":
                raise SageV2Error(
                    RuntimeErrorInfo(
                        code="interaction.invalid_input_role",
                        category=ErrorCategory.VALIDATION,
                        message="user-input interactions accept only user messages",
                        safe_to_resume=True,
                    )
                )
            normalized.append(
                item.model_copy(
                    update={
                        "metadata": {
                            **item.metadata,
                            "interaction_id": interaction_id,
                            "interaction_decision": decision,
                        }
                    }
                )
            )
        return tuple(normalized)

    async def _commit_interaction_input(
        self,
        run,
        state,
        items,
        interaction_id,
        context,
    ) -> RunSnapshot:
        drafts = []
        for input_item in items:
            item_id = new_id("item")
            data = MessageItemData(
                role=input_item.role,
                content=input_item.content,
                metadata=input_item.metadata,
            )
            item = self._item(
                item_id,
                run.run_id,
                state.turn_id,
                None,
                data,
            )
            drafts.append(
                EventDraft(
                    type="message.completed",
                    turn_id=state.turn_id,
                    item_id=item_id,
                    interaction_id=interaction_id,
                    data=ItemEventData(operation="completed", item=item),
                    source=EventSource(
                        source_type=EventSourceType.USER,
                        source_id=context.actor.principal_id,
                    ),
                )
            )
        result = await self.runtime.session_store.commit_run(
            run_id=run.run_id,
            expected_revision=run.revision,
            expected_states={RunState.RUNNING},
            new_state=RunState.RUNNING,
            drafts=tuple(drafts),
            context=context,
            idempotency_key=f"interaction-input:{interaction_id}",
        )
        return result.run

    async def _complete(self, run, state, step_id, context) -> RunSnapshot:
        completed = await self.lifecycle.commit(
            run,
            new_state=RunState.COMPLETED,
            expected_states={RunState.RUNNING},
            drafts=(
                EventDraft(
                    type="step.completed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    data=StepEventData(state="completed", attempt=state.step_number),
                ),
                EventDraft(
                    type="turn.completed",
                    turn_id=state.turn_id,
                    data=TurnEventData(state="completed", stop_reason="completed"),
                ),
                EventDraft(
                    type="run.completed",
                    data=RunEventData(state="completed"),
                ),
            ),
            context=context,
            idempotency_key=f"loop-complete:{run.run_id}:{state.step_number}",
        )
        await self._release_run_resources(run.run_id)
        return completed

    async def _fail(self, run, state, step_id, error, context) -> RunSnapshot:
        require_execution_ownership()
        if is_lease_loss(error):
            raise SageV2Error(error)
        error = localize_error(error, context.language)
        current = await self.runtime.get_run(run.run_id)
        if current.state in TERMINAL_RUN_STATES:
            await self._release_run_resources(run.run_id)
            return current
        if current.state == RunState.SUSPEND_REQUESTED and error.category == ErrorCategory.CANCELLED:
            return await self._suspend_at_safe_point(current, state.model_copy(update={
                "retry_model_step": state.pending_response_step_id is None}), context)
        # Retryability describes execution safety, not a reason to lock the
        # conversation behind a pending interaction. Explicit approvals, manual
        # pauses and uncertain side effects have dedicated suspension paths.
        if error.metadata.get("budget_scope") == "run_tree":
            from sagents.v2.runtime.execution.budgets import stop_budget_descendants
            await stop_budget_descendants(self.runtime, current, context)
        if error.code.startswith("model.") or "model_failure" in error.metadata:
            from sagents.v2.model.recovery_presentation import failure_presentation
            summary = failure_presentation(error, language=context.language,
                tool_call_ids=tuple(m.tool_call_id for m in state.messages if m.role == "tool" and m.tool_call_id),
                correlation_id=run.run_id)
            error = error.model_copy(update={"message": summary["message"],
                "metadata": {**error.metadata, "failure_summary": summary}})
        command = await self.runtime.session_store.get_start_command(run.run_id)
        recovery = error_recovery_payload(
            error,
            context.language,
            resumable=False,
            interactive=not command.config.autonomous_error_recovery,
        )
        error = error.model_copy(
            update={
                "metadata": {
                    **error.metadata,
                    "recovery_questionnaire": recovery,
                }
            }
        )
        failed = await self.lifecycle.commit(
            current,
            new_state=RunState.FAILED,
            expected_states={
                RunState.RUNNING,
                RunState.SUSPEND_REQUESTED,
                RunState.RESUMING,
            },
            drafts=(
                EventDraft(
                    type="step.failed",
                    turn_id=state.turn_id,
                    step_id=step_id,
                    data=StepEventData(
                        state="failed", attempt=state.step_number, error=error
                    ),
                ),
                EventDraft(
                    type="turn.failed",
                    turn_id=state.turn_id,
                    data=TurnEventData(state="failed", error=error),
                ),
                EventDraft(
                    type="run.failed",
                    data=RunEventData(state="failed", error=error),
                ),
            ),
            context=context,
            idempotency_key=f"loop-fail:{run.run_id}:{state.step_number}:{error.code}",
        )
        await self._release_run_resources(run.run_id)
        return failed

    async def _cancel_resolved_interaction(self, run, interaction_id, context):
        while run.state not in TERMINAL_RUN_STATES:
            receipt = await self.runtime.cancel_run(
                CancelRun(
                    run_id=run.run_id,
                    expected_revision=run.revision,
                    idempotency_key=f"interaction-cancel:{interaction_id}",
                    reason="interaction_cancelled",
                ),
                context,
            )
            if receipt.error is not None and receipt.error.code != "run.revision_conflict":
                raise SageV2Error(receipt.error)
            # A concurrent pause/steer may advance the revision after resume.
            # The accepted cancellation decision still applies to this Run.
            run = await self.runtime.get_run(run.run_id)
        await self._release_run_resources(run.run_id)
        return run

    async def _release_run_resources(self, run_id: str) -> None:
        """Best-effort cleanup after the durable Run reached a terminal state."""

        self._prepared_tool_selection_runs.discard(run_id)
        self._last_skill_states.pop(run_id, None)
        self._budget_usage_cache.pop(run_id, None)
        if type(self.context_assembler) is DefaultContextAssembler:
            self.context_assembler.release_run(run_id)
        release_history = getattr(self.ledger_rebuilder, "release_history", None)
        if callable(release_history):
            release_history(run_id)
        providers = (
            self.tool_selection_policy,
            self.tool_catalog,
            self.tool_executor,
        )
        seen: set[int] = set()
        for provider in providers:
            if id(provider) in seen:
                continue
            seen.add(id(provider))
            release = getattr(provider, "release_run", None)
            if not callable(release):
                continue
            try:
                result = release(run_id)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                # Terminal state is already durable. Cleanup failure must not
                # turn a completed/failed Run into a caller-visible failure.
                continue

    async def _commit_running(
        self, run, context, drafts, *, expected_states=None, recovery_state=None,
        ledger_digest: str | None = None,
    ) -> RunSnapshot:
        with observe_state_commit(run, drafts):
            snapshot = None
            if self._checkpoint_skills and self.skill_loader is not None:
                from sagents.v2.contracts.events import SkillStateEventData

                snapshot = await self.skill_loader.snapshot_run(run.run_id)
                if snapshot != self._last_skill_states.get(run.run_id):
                    drafts = (
                        *drafts,
                        EventDraft(
                            type="skill.state", data=SkillStateEventData(state=snapshot)
                        ),
                    )
            checkpoint = None
            if recovery_state is not None:
                if snapshot is not None:
                    recovery_state = recovery_state.model_copy(
                        update={"skill_state": snapshot}
                    )
                with measure_framework_phase("agent_checkpoint_encode"):
                    encoded = await self._checkpoint_history.encode(
                        run.session_id, recovery_state.model_copy(update={"execution_checkpoint": True}), context,
                        ledger_digest=ledger_digest or self._ledger_digest(recovery_state.messages),
                    )
                checkpoint = Checkpoint(
                    checkpoint_id=new_id("checkpoint"),
                    checkpoint_codec_version=AgentLoopCheckpointCodec.version,
                    session_id=run.session_id,
                    run_id=run.run_id,
                    run_sequence=run.last_run_sequence + len(drafts) + 1,
                    session_revision=run.accepted_session_revision,
                    state=encoded,
                    resolved_spec_hash=run.resolved_spec_hash,
                    created_at=self.clock(),
                )
                drafts = (
                    *drafts,
                    EventDraft(
                        type="checkpoint.committed",
                        turn_id=recovery_state.turn_id,
                        data=CheckpointEventData(
                            checkpoint_id=checkpoint.checkpoint_id,
                            checkpoint_codec_version=checkpoint.checkpoint_codec_version,
                            run_sequence=checkpoint.run_sequence,
                            session_revision=checkpoint.session_revision,
                        ),
                    ),
                )
            committed = await self.lifecycle.commit(
                run,
                expected_states=expected_states or {RunState.RUNNING},
                new_state=run.state,
                drafts=drafts,
                context=context,
                idempotency_key=new_id("loop_commit"),
                checkpoint=checkpoint,
            )
            if snapshot is not None:
                self._last_skill_states[run.run_id] = snapshot
            return committed

    def _item(
        self, item_id, run_id, turn_id, step_id, data, status=ItemStatus.COMPLETED
    ) -> ItemSnapshot:
        now = self.clock()
        encoded = json.dumps(
            data.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        return ItemSnapshot(
            item_id=item_id,
            run_id=run_id,
            turn_id=turn_id,
            step_id=step_id,
            status=status,
            data=data,
            content_hash=f"sha256:{hashlib.sha256(encoded).hexdigest()}",
            created_at=now,
            updated_at=now,
        )

    def _partial_item_draft(
        self,
        run_id,
        turn_id,
        step_id,
        item_id,
        content,
        *,
        reasoning,
        status=ItemStatus.SUSPENDED,
    ) -> EventDraft:
        data = (
            ReasoningItemData(content=(TextBlock(text=content),))
            if reasoning
            else MessageItemData(role="assistant", content=(TextBlock(text=content),))
        )
        item = self._item(
            item_id,
            run_id,
            turn_id,
            step_id,
            data,
            status=status,
        )
        return EventDraft(
            type="item.completed",
            turn_id=turn_id,
            step_id=step_id,
            item_id=item_id,
            data=ItemEventData(operation="completed", item=item),
        )

    async def _persist_followup_user_messages(
        self, run, results, context, turn_id, step_id
    ) -> tuple[RunSnapshot, tuple[ModelMessage, ...]]:
        messages = tuple(
            message
            for result in results
            for message in self._followup_user_messages(result)
        )
        if not messages:
            return run, ()
        existing = {
            event.item_id
            for event in await self.runtime.session_store.read_events(run.run_id)
        }
        drafts = tuple(
            draft
            for draft in self._followup_user_message_drafts(
                run, results, turn_id, step_id
            )
            if draft.item_id not in existing
        )
        if drafts:
            run = await self._commit_running(
                run, context, drafts, expected_states={run.state}
            )
        return run, messages

    def _followup_user_message_drafts(self, run, results, turn_id, step_id) -> tuple[EventDraft, ...]:
        """Bind supplemental model context atomically to its tool result.

        Deterministic Item identities also make legacy deferred publication
        idempotent when recovery encounters an already-persisted follow-up.
        """
        drafts = []
        for result in results:
            for index, message in enumerate(self._followup_user_messages(result)):
                key = f"{run.run_id}:{result.operation_id}:{index}"
                item_id = "item_followup_" + hashlib.sha256(key.encode()).hexdigest()
                item = self._item(
                    item_id,
                    run.run_id,
                    turn_id,
                    step_id,
                    MessageItemData(
                        role="user",
                        content=message.content,
                        metadata=message.metadata,
                    ),
                )
                drafts.append(
                    EventDraft(
                        type="message.completed",
                        turn_id=turn_id,
                        step_id=step_id,
                        item_id=item_id,
                        data=ItemEventData(operation="completed", item=item),
                    )
                )
        return tuple(drafts)

    @classmethod
    def _ledger_messages_for_tool_result(cls, result) -> tuple[ModelMessage, ...]:
        return cls._ledger_messages_for_tool_batch((result,))

    @classmethod
    def _ledger_messages_for_tool_batch(cls, results) -> tuple[ModelMessage, ...]:
        return (
            *(cls._tool_result_message(result) for result in results),
            *(
                message
                for result in results
                for message in cls._followup_user_messages(result)
            ),
        )

    @staticmethod
    def _tool_result_message(result) -> ModelMessage:
        content = result.content
        if not content and result.error is not None:
            content = (TextBlock(text=error_diagnostic_message(result.error)),)
        metadata = dict(result.metadata)
        metadata.pop("followup_user_message", None)
        return ModelMessage(
            role="tool",
            tool_call_id=result.tool_call_id,
            content=content,
            metadata=metadata,
        )

    @staticmethod
    def _followup_user_messages(result) -> tuple[ModelMessage, ...]:
        raw = result.metadata.get("followup_user_message")
        if not isinstance(raw, dict):
            return ()
        blocks = []
        for block in raw.get("content") or ():
            if not isinstance(block, dict):
                continue
            kind = block.get("kind")
            if kind == "text":
                blocks.append(TextBlock(text=str(block.get("text") or "")))
            elif kind == "image":
                uri = block.get("uri")
                if not uri:
                    continue
                blocks.append(
                    ImageBlock(
                        uri=str(uri),
                        mime_type=str(block.get("mime_type") or "image/jpeg"),
                        alt=block.get("alt"),
                    )
                )
            elif kind == "audio" and block.get("uri") and block.get("mime_type"):
                blocks.append(AudioBlock(uri=block["uri"], mime_type=block["mime_type"]))
            elif kind == "file" and block.get("uri") and block.get("name"):
                blocks.append(FileBlock(
                    uri=block["uri"], name=block["name"], mime_type=block.get("mime_type"),
                    size=block.get("size"),
                ))
        if not blocks:
            return ()
        metadata = raw.get("metadata")
        return (
            ModelMessage(
                role="user",
                content=tuple(blocks),
                metadata=metadata if isinstance(metadata, dict) else {},
            ),
        )

    @staticmethod
    def _response_fingerprint(response) -> str:
        payload = {
            "text": response.text,
            "tools": [],  # Retain compatibility with persisted text-only fingerprints.
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _trailing_repeat_count(values) -> int:
        if not values:
            return 0
        latest = values[-1]
        count = 0
        for value in reversed(values):
            if value != latest:
                break
            count += 1
        return count

    def _assert_resolved_spec_compatible(
        self, run_hash: str, *, checkpoint_hash: str | None = None
    ) -> None:
        """Fail closed when a Run is routed to a different resolved runtime.

        A persisted hash is only useful when the executing composition checks
        it.  This prevents a queued Run or checkpoint from silently resuming
        against changed tools, policies, prompts, or model bindings.
        """

        expected = self.expected_resolved_spec_hash
        if expected is None:
            return
        observed = {run_hash}
        if checkpoint_hash is not None:
            observed.add(checkpoint_hash)
        if observed == {expected}:
            return
        raise SageV2Error(
            RuntimeErrorInfo(
                code="loop.resolved_spec_incompatible",
                category=ErrorCategory.UNSUPPORTED_SCHEMA,
                message="run was created by an incompatible resolved runtime",
                safe_to_resume=False,
                metadata={
                    "expected_resolved_spec_hash": expected,
                    "run_resolved_spec_hash": run_hash,
                    "checkpoint_resolved_spec_hash": checkpoint_hash,
                },
            )
        )

    @staticmethod
    def _conflict(code, message) -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code=code,
                category=ErrorCategory.CONFLICT,
                message=message,
                safe_to_resume=True,
            )
        )
