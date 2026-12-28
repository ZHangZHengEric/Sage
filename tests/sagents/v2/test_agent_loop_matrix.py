from __future__ import annotations

from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.agent.policy.approval_memory import ApprovalMemory
    from sagents.v2.tool.contracts import ToolCall
    from sagents.v2.tool.provider import ToolExecutor

from sagents.v2.contracts.items import ImageBlock
from sagents.v2.contracts.items import ItemSnapshot

from sagents.v2.contracts.events import ContinuationEventData
from sagents.v2.contracts.events import InteractionEventData
from sagents.v2.contracts.items import MessageItemData
from sagents.v2.model.provider import ModelProvider
from sagents.v2.contracts.events import PolicyEventData
from sagents.v2.contracts.events import RunEventData
from sagents.v2.contracts.run_state import RunSnapshot
from sagents.v2.contracts.events import StepEventData
from sagents.v2.contracts.events import UsageEventData

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from sagents.v2.agent.engine import AgentLoopEngine
from sagents.v2.agent.persistence import digest_ledger
from sagents.v2.agent.observed import ObservedRunDriver
from sagents.v2.agent.stream_batcher import StreamEventBatcher
from sagents.v2.agent.state import AgentLoopCheckpointCodec, AgentLoopCheckpointState
from sagents.v2.model.contracts import (
    ModelCapabilities,
    ModelEventKind,
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
)
from sagents.v2.testing.plugins.scripted_model import (
    ScriptedModelProvider,
    ScriptedModelStep,
)
from sagents.v2.tool.contracts import (
    CancelSemantics,
    ReconcileResult,
    ReconcileState,
    SideEffectLevel,
    ToolDefinition,
    ToolExecutionResult,
)
from sagents.v2.tool.plugins.ephemeral import (
    InMemoryToolCatalog,
    InMemoryToolExecutor,
)
from sagents.v2.tool.plugins.selection_lexical import LexicalToolSelectionPolicy
from sagents.v2.tool.plugins.selection_recent import RecentToolSelectionPolicy
from sagents.v2.agent.policy.continuation import (
    ContinuationAction,
    ContinuationDecision,
    ContinuationSignals,
    InteractionDraft,
)
from sagents.v2.agent.policy.plugins.approval_memory import SessionApprovalMemory
from sagents.v2.agent.policy.tool_policy import ApprovalStrategy
from sagents.v2.agent.policy.plugins.tool_policy import DefaultToolPolicy
from sagents.v2.agent.policy.plugins.judge import (
    LLMContinuationJudge,
    LLMJudgeContinuationPolicy,
)
from sagents.v2.contracts.commands import (
    CommandDecision,
    CancelRun,
    InputItem,
    PauseRun,
    ReplyInteraction,
    ResumeRun,
    RunConfig,
    StartRun,
)
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.events import ItemEventData, ToolEventData
from sagents.v2.contracts.items import (
    ItemStatus,
    JsonBlock,
    TextBlock,
    ToolResultItemData,
    UsageSummary,
)
from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
)
from sagents.v2.contracts.run_state import RunState
from sagents.v2.context import ContextBudget, DefaultContextAssembler
from sagents.v2.runtime import HarnessRuntime
from sagents.v2.runtime.session import FilesystemSessionStore
from sagents.v2.testing.runtime import ephemeral_runtime
from sagents.v2.runtime.session.contracts import EventDraft


CONTEXT = RequestContext(
    actor=ActorRef(
        principal_id="user_1",
        principal_type=PrincipalType.USER,
        tenant_id="tenant_1",
        scopes=("filesystem:write",),
    )
)


READ_TOOL = ToolDefinition(
    name="read_value",
    description="read a value",
    input_schema={
        "type": "object",
        "properties": {"key": {"type": "string"}},
        "required": ["key"],
        "additionalProperties": False,
    },
    side_effect_level=SideEffectLevel.READ,
)
WRITE_TOOL = ToolDefinition(
    name="write_value",
    description="write a value",
    input_schema={
        "type": "object",
        "properties": {
            "key": {"type": "string"},
            "value": {"type": "string"},
        },
        "required": ["key", "value"],
        "additionalProperties": False,
    },
    side_effect_level=SideEffectLevel.WRITE,
    required_scopes=("filesystem:write",),
)


def completed(text="done", *, calls=(), input_tokens=5, output_tokens=2):
    return ModelStreamEvent(
        kind=ModelEventKind.COMPLETED,
        response=ModelResponse(
            response_id="response_1",
            text=text,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            usage=UsageSummary(input_tokens=input_tokens, output_tokens=output_tokens),
        ),
    )


def tool_call(name="read_value", arguments=None):
    return ModelToolCall(
        tool_call_id="call_1",
        name=name,
        arguments=arguments
        or ({"key": "answer"} if name == "read_value" else {"key": "a", "value": "1"}),
    )


async def tool_handler(call, context):
    value = call.arguments.get("value", "42")
    return ToolExecutionResult(
        tool_call_id=call.tool_call_id,
        operation_id=call.operation_id,
        content=(TextBlock(text=value),),
    )


class UncertainToolExecutor:
    def __init__(self, states, *, safe_to_resume=True):
        self.safe_to_resume = safe_to_resume
        self.states = list(states)
        self.calls = []
        self.reconciliations = []

    async def execute(self, call, context):
        self.calls.append(call)
        raise SageV2Error(
            RuntimeErrorInfo(
                code="tool.response_lost",
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                message="the request may have committed before the response was lost",
                safe_to_resume=self.safe_to_resume,
            )
        )

    async def reconcile(self, operation_id, context):
        self.reconciliations.append(operation_id)
        state = self.states.pop(0) if self.states else ReconcileState.UNKNOWN
        call = self.calls[0]
        if state == ReconcileState.SUCCEEDED:
            return ReconcileResult(
                operation_id=operation_id,
                state=state,
                result=ToolExecutionResult(
                    tool_call_id=call.tool_call_id,
                    operation_id=operation_id,
                    content=(TextBlock(text="42"),),
                ),
            )
        if state == ReconcileState.FAILED:
            return ReconcileResult(
                operation_id=operation_id,
                state=state,
                error=RuntimeErrorInfo(
                    code="tool.remote_failed",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="remote system confirmed failure",
                    safe_to_resume=True,
                ),
            )
        return ReconcileResult(operation_id=operation_id, state=state)


async def setup_loop(
    model,
    *,
    tools=(READ_TOOL, WRITE_TOOL),
    handlers=None,
    max_steps=10,
    max_output_tokens=None,
    max_total_tokens=None,
    deadline_seconds=None,
    transient_retry_limit=3,
    automatic_stage_continuation=False,
    autonomous_error_recovery=False,
    max_stages=None,
    clock=None,
    actor_context=CONTEXT,
    flow_boundary=None,
    continuation_signal_provider=None,
    continuation_policy=None,
    tool_selection_policy=None,
    response_language=None,
    invocation_mode=None,
    automatic_memory_recall=False,
    memory_recall_query_generator=None,
    context_assembler=None,
    trace_sink=None,
    log_sink=None,
    tool_policy=None,
    approval_memory=None,
    runtime=None,
):
    runtime = runtime or ephemeral_runtime()
    handle = await runtime.start_run(
        StartRun(
            agent_id="agent_test",
            input=(InputItem(role="user", content=(TextBlock(text="do task"),)),),
            config=RunConfig(
                model_bindings={"primary": "test-model"},
                max_steps=max_steps,
                max_output_tokens=max_output_tokens,
                max_total_tokens=max_total_tokens,
                deadline_seconds=deadline_seconds,
                transient_retry_limit=transient_retry_limit,
                automatic_stage_continuation=automatic_stage_continuation,
                autonomous_error_recovery=autonomous_error_recovery,
                max_stages=max_stages,
                flow_boundary=flow_boundary,
                metadata=(
                    {"response_language": response_language}
                    if response_language
                    else {}
                ),
            ),
            resolved_spec_hash="sha256:agent",
            idempotency_key="start_1",
            invocation_mode=invocation_mode,
        ),
        actor_context,
    )
    catalog = InMemoryToolCatalog(tuple(tools))
    executor = InMemoryToolExecutor(
        {tool.name: tool for tool in tools},
        handlers
        or {
            "read_value": tool_handler,
            "write_value": tool_handler,
        },
    )
    loop_kwargs: dict[str, Any] = dict(
        runtime=runtime,
        model=model,
        tool_catalog=catalog,
        tool_executor=executor,
    )
    if clock is not None:
        loop_kwargs["clock"] = clock
    if continuation_signal_provider is not None:
        loop_kwargs["continuation_signal_provider"] = continuation_signal_provider
    if continuation_policy is not None:
        loop_kwargs["continuation_policy"] = continuation_policy
    if tool_selection_policy is not None:
        loop_kwargs["tool_selection_policy"] = tool_selection_policy
    if automatic_memory_recall:
        loop_kwargs["automatic_memory_recall"] = True
    if memory_recall_query_generator is not None:
        loop_kwargs["memory_recall_query_generator"] = memory_recall_query_generator
    if context_assembler is not None:
        loop_kwargs["context_assembler"] = context_assembler
    if tool_policy is not None:
        loop_kwargs["tool_policy"] = tool_policy
    if approval_memory is not None:
        # 传 callable 时用 runtime 现场构造（例如 SessionApprovalMemory(store)）。
        loop_kwargs["approval_memory"] = (
            approval_memory(runtime) if callable(approval_memory) else approval_memory
        )
    if trace_sink is not None or log_sink is not None:
        loop = ObservedRunDriver(
            **loop_kwargs,
            trace_sink=trace_sink,
            log_sink=log_sink,
        )
    else:
        loop = AgentLoopEngine(**loop_kwargs)
    return runtime, handle, loop, executor


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "expect_loop"),
    [
        ("narration", True), ("result", False), ("arguments", False),
        ("empty_result", False), ("pending_job", False),
    ],
)
async def test_tool_cycle_uses_settled_evidence_instead_of_narration(changes, expect_loop):
    # A pending status is also a legitimate repeat for a read-only polling tool.
    tool = READ_TOOL if changes == "pending_job" else WRITE_TOOL
    repeat_count = 14 if changes == "pending_job" else 8
    calls = 0

    async def execute(call, context):
        nonlocal calls
        calls += 1
        if changes == "pending_job":
            content = (JsonBlock(value={"status": "running", "task_id": "job_1"}),)
        elif changes == "empty_result":
            content = ()
        else:
            content = (TextBlock(text=f"result {calls}" if changes == "result" else "same evidence"),)
        return ToolExecutionResult(
            tool_call_id=call.tool_call_id, operation_id=call.operation_id, content=content,
        )

    model = ScriptedModelProvider((
        *(ScriptedModelStep(events=(completed(
            f"Checking again, attempt {index}" if changes == "narration" else "Checking again",
            calls=(ModelToolCall(
                tool_call_id=f"call_{index}", name=tool.name,
                arguments={"key": "record"} if changes == "pending_job" else {
                    "key": "record", "value": str(index) if changes == "arguments" else "same",
                },
            ),),
        ),)) for index in range(repeat_count)),
        ScriptedModelStep(events=(completed("done"),)),
    ))
    runtime, handle, loop, _ = await setup_loop(
        model, tools=(tool,), handlers={tool.name: execute},
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
        autonomous_error_recovery=True, max_steps=repeat_count + 4,
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    decisions = [
        event.data.reason_code
        for event in await runtime.session_store.read_events(handle.run_id)
        if isinstance(event.data, ContinuationEventData)
    ]
    if expect_loop:
        assert result.state == RunState.FAILED
        assert "loop.pattern_correction" in decisions
        assert decisions[-1] == "loop.repeated_pattern"
        assert calls == 6
    else:
        assert result.state == RunState.COMPLETED
        assert not any(reason.startswith("loop.") for reason in decisions)
        assert calls == repeat_count


@pytest.mark.asyncio
@pytest.mark.parametrize("first_step", [True, False], ids=("first-step", "next-step"))
@pytest.mark.parametrize(
    "configuration_changes", [False, True],
    ids=("reuse-identical-checkpoint", "new-capability-revision"),
)
async def test_restart_between_step_checkpoints(
    tmp_path, monkeypatch, configuration_changes, first_step,
):
    store = FilesystemSessionStore(tmp_path / "sessions")
    runtime = HarnessRuntime(store)
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed("checking", calls=(tool_call(),)),)),
    ))
    effects = []

    async def execute(call, context):
        effects.append(call.operation_id)
        return await tool_handler(call, context)

    _, handle, loop, _ = await setup_loop(
        model, runtime=runtime, tools=(READ_TOOL,), handlers={READ_TOOL.name: execute},
    )
    original_commit = store.commit_run
    completed_checkpoint = None
    next_checkpoint = None
    next_step_started = False

    class Configuration:
        revision = 1

        async def prepare(self, run_id, context):
            changed = (
                configuration_changes and completed_checkpoint is not None and self.revision == 1
            )
            if changed:
                self.revision = 2
            return changed

        async def verify_checkpoint(self, run_id, expected_revision):
            verified_revisions.append(expected_revision)

    verified_revisions = []
    configuration = Configuration()
    loop.self_configuration = configuration
    previous_boundary = "turn.started" if first_step else "step.completed"

    async def checkpoint_probe(**kwargs):
        nonlocal completed_checkpoint, next_checkpoint, next_step_started
        kinds = {draft.type for draft in kwargs["drafts"]}
        if previous_boundary in kinds and kwargs.get("checkpoint") is not None:
            completed_checkpoint = kwargs["checkpoint"]
        elif "step.started" in kinds and completed_checkpoint is not None:
            next_step_started = True
            next_checkpoint = kwargs["checkpoint"]
        return await original_commit(**kwargs)

    monkeypatch.setattr(store, "commit_run", checkpoint_probe)
    at_boundary = asyncio.Event()
    original_stream = loop._stream_model

    async def interrupt_request(*args, **kwargs):
        if next_step_started:
            at_boundary.set()
            await asyncio.Event().wait()
        return await original_stream(*args, **kwargs)

    monkeypatch.setattr(loop, "_stream_model", interrupt_request)
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    try:
        await asyncio.wait_for(at_boundary.wait(), 5)
        assert completed_checkpoint is not None
        assert completed_checkpoint.state["self_configuration_revision"] == 1
        if configuration_changes:
            assert next_checkpoint is not None
            assert next_checkpoint.state["self_configuration_revision"] == 2
            assert completed_checkpoint.state["ledger_digest"] == next_checkpoint.state["ledger_digest"]
        else:
            assert next_checkpoint is None
        latest = await store.get_latest_checkpoint(handle.run_id)
        expected = next_checkpoint if configuration_changes else completed_checkpoint
        assert latest.checkpoint_id == expected.checkpoint_id
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await store.close()

    reopened = FilesystemSessionStore(tmp_path / "sessions")
    steps = (ScriptedModelStep(events=(completed("done"),)),)
    if first_step:
        steps = (ScriptedModelStep(events=(completed("checking", calls=(tool_call(),)),)), *steps)
    recovered_model = ScriptedModelProvider(steps)
    recovered = AgentLoopEngine(
        runtime=HarnessRuntime(reopened), model=recovered_model,
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=InMemoryToolExecutor({READ_TOOL.name: READ_TOOL}, {READ_TOOL.name: execute}),
    )
    recovered.self_configuration = configuration
    try:
        result = await recovered.recover_interrupted(handle.run_id, CONTEXT)
        assert result is not None and result.state == RunState.COMPLETED
        assert len(effects) == 1
        events = await reopened.read_events(handle.run_id)
        assert sum(event.type == "tool.call.succeeded" for event in events) == 1
        assert len(recovered_model.requests) == len(steps)
        assert verified_revisions == [2 if configuration_changes else 1]
        assert any(
            message.role == "tool" and any(isinstance(block, TextBlock) and block.text == "42" for block in message.content)
            for message in recovered_model.requests[-1].messages
        )
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_step_start_checkpoints_skill_changes_written_as_events(monkeypatch):
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed(),)),))
    runtime, handle, loop, _ = await setup_loop(model)
    store = runtime.session_store
    checkpoints = {}
    original_commit = store.commit_run

    class SkillState:
        history_initialized = False

        async def snapshot_run(self, run_id):
            return {"history_initialized": self.history_initialized}

    skill_state = SkillState()
    loop.persistence.skill_loader = skill_state
    original_prepare = loop._prepare_tool_selection

    async def commit_skill_change(**kwargs):
        if not skill_state.history_initialized:
            skill_state.history_initialized = True
            run = await runtime.get_run(kwargs["run_id"])
            await loop.persistence.commit_running(run, CONTEXT, ())
        await original_prepare(**kwargs)

    async def record_checkpoint(**kwargs):
        for draft in kwargs["drafts"]:
            if draft.type in {"turn.started", "step.started"}:
                checkpoints[draft.type] = kwargs["checkpoint"]
        return await original_commit(**kwargs)

    monkeypatch.setattr(loop, "_prepare_tool_selection", commit_skill_change)
    monkeypatch.setattr(store, "commit_run", record_checkpoint)
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert checkpoints["turn.started"].state["skill_state"] == {"history_initialized": False}
    assert checkpoints["step.started"].state["skill_state"] == {"history_initialized": True}


def test_incremental_checkpoint_hash_and_request_size_match_legacy_serialization():
    import hashlib
    import json
    from sagents.v2.agent.persistence import LedgerDigest

    messages = (
        ModelMessage(role="user", content=(TextBlock(text="检查 🧪\n"),),
                     metadata={"source_run_id": "old", "source_item_id": "item", "nested": {"b": 1e-7, "a": "é"}}),
        ModelMessage(role="assistant", tool_calls=(tool_call(),)),
    )
    payload = [message.model_dump(mode="json") for message in messages]
    assert AgentLoopEngine._request_characters(messages) == len(json.dumps(payload))
    for message in payload:
        for field in ("source_session_id", "source_run_id", "source_item_id"):
            message["metadata"].pop(field, None)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert digest_ledger(messages) == f"sha256:{hashlib.sha256(encoded).hexdigest()}"
    assert digest_ledger(()) == f"sha256:{hashlib.sha256(b'[]').hexdigest()}"
    incremental = LedgerDigest()
    for ledger in (messages[:1], messages, messages[::-1], messages[:1], (), messages):
        assert incremental.calculate(ledger) == digest_ledger(ledger)


@pytest.mark.asyncio
async def test_terminal_run_releases_ephemeral_agent_caches():
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    runtime, handle, loop, _ = await setup_loop(model)
    rid = handle.run_id
    for key in (rid, "other"):
        loop.persistence._skill_states[key] = {"snapshot": key}
        loop._budget_usage_cache[key] = (0, 0)
        loop.context_assembler._projection_signatures[key] = ("digest", "none")
    assert (await loop.execute(rid, CONTEXT)).state == RunState.COMPLETED
    assert (await runtime.get_run(rid)).state == RunState.COMPLETED
    for cache in (loop.persistence._skill_states, loop._budget_usage_cache, loop.context_assembler._projection_signatures):
        assert rid not in cache and "other" in cache


@pytest.mark.asyncio
async def test_burst_model_stream_coalesces_durable_control_reads(monkeypatch):
    chunks = (ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="x"),) * 200
    model = ScriptedModelProvider((ScriptedModelStep(events=(*chunks, completed("x" * 200))),))
    runtime, handle, loop, _ = await setup_loop(model)
    get_run = runtime.get_run
    reads = 0

    async def counted_get_run(run_id):
        nonlocal reads
        reads += 1
        return await get_run(run_id)

    monkeypatch.setattr(runtime, "get_run", counted_get_run)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert reads < len(chunks) // 4


@pytest.mark.asyncio
async def test_default_policy_and_continuation_commit_adjacent_events_atomically(monkeypatch):
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
        ScriptedModelStep(events=(completed(),)),
    ))
    runtime, handle, loop, _ = await setup_loop(model)
    transactions = []
    commit = loop.persistence.lifecycle.commit

    async def record(run, **kwargs):
        transactions.append(tuple(draft.type for draft in kwargs["drafts"]))
        return await commit(run, **kwargs)

    monkeypatch.setattr(loop.persistence.lifecycle, "commit", record)
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert (
        "tool.call.proposed", "policy.decision.recorded", "tool.call.dispatching", "tool.call.started",
    ) in transactions
    assert ("continuation.decided", "step.completed", "checkpoint.committed") in transactions
    assert ("turn.started", "checkpoint.committed") in transactions
    assert transactions.count(("step.started",)) == 2
    assert ("continuation.decided", "step.completed", "turn.completed", "run.completed") in transactions
    assert sum("checkpoint.committed" in transaction for transaction in transactions) == 4
    events = await runtime.session_store.read_events(handle.run_id)
    assert sum(event.type == "tool.call.succeeded" for event in events) == 1


@pytest.mark.asyncio
async def test_loop_rejects_run_from_a_different_resolved_spec():
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    runtime, handle, _, executor = await setup_loop(model)
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL, WRITE_TOOL)),
        tool_executor=executor,
        expected_resolved_spec_hash="sha256:different",
    )

    with pytest.raises(SageV2Error) as incompatible:
        await loop.execute(handle.run_id, CONTEXT)

    assert incompatible.value.info.code == "loop.resolved_spec_incompatible"
    assert incompatible.value.info.safe_to_resume is False
    assert (await runtime.get_run(handle.run_id)).state == RunState.QUEUED


@pytest.mark.asyncio
async def test_worker_restart_recovers_started_tool_as_manual_resolution_barrier():
    dispatched = asyncio.Event()
    never_finish = asyncio.Event()

    async def interrupted_handler(call, context):
        del call, context
        dispatched.set()
        await never_finish.wait()

    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed(calls=(tool_call(),)),)),)
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(READ_TOOL,),
        handlers={"read_value": interrupted_handler},
    )
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(dispatched.wait(), timeout=1)
    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution
    assert (await runtime.get_run(handle.run_id)).state == RunState.RUNNING
    assert any(
        event.type == "tool.call.unknown"
        for event in await runtime.session_store.read_events(handle.run_id)
    )

    unexpected_dispatches = 0

    async def must_not_replay(call, context):
        del call, context
        nonlocal unexpected_dispatches
        unexpected_dispatches += 1
        return ToolExecutionResult(
            tool_call_id="unexpected",
            operation_id="unexpected",
        )

    recovered_loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, ScriptedModelProvider(())),
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=InMemoryToolExecutor(
            {"read_value": READ_TOOL}, {"read_value": must_not_replay}
        ),
        expected_resolved_spec_hash="sha256:agent",
    )
    recovered = await recovered_loop.recover_interrupted(handle.run_id, CONTEXT)

    assert recovered is not None
    assert recovered.state == RunState.SUSPENDED
    assert unexpected_dispatches == 0
    suspension = await runtime.session_store.get_suspension(cast(str, recovered.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    assert interaction.payload["reason"] == "tool_outcome_unknown"
    assert interaction.payload["arguments"] == {"key": "answer"}
    assert interaction.payload["side_effect_level"] == "read"
    assert "reconcile" not in interaction.allowed_decisions


@pytest.mark.asyncio
async def test_worker_restart_suspends_when_started_tool_lost_its_proposal():
    runtime, handle, _, _ = await setup_loop(ScriptedModelProvider(()))
    running = await runtime.start_execution(
        run_id=handle.run_id,
        expected_revision=handle.run_revision,
        context=CONTEXT,
        idempotency_key="missing-proposal:start",
    )
    committed = await runtime.session_store.commit_run(
        run_id=running.run_id,
        expected_revision=running.revision,
        expected_states={RunState.RUNNING},
        new_state=RunState.RUNNING,
        drafts=(
            EventDraft(
                type="tool.call.started",
                turn_id="turn_1",
                step_id="step_1",
                data=ToolEventData(
                    tool_call_id="call_1",
                    tool_name="read_value",
                    state="started",
                    operation_id="operation_1",
                    idempotency_key="tool_1",
                ),
            ),
        ),
        context=CONTEXT,
        idempotency_key="missing-proposal:event",
    )
    assert committed.run.state == RunState.RUNNING
    recovered_loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, ScriptedModelProvider(())),
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=InMemoryToolExecutor({"read_value": READ_TOOL}, {}),
        expected_resolved_spec_hash="sha256:agent",
    )

    recovered = await recovered_loop.recover_interrupted(handle.run_id, CONTEXT)

    assert recovered is not None
    assert recovered.state == RunState.SUSPENDED
    suspension = await runtime.session_store.get_suspension(cast(str, recovered.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    assert interaction.payload["error_code"] == "tool.recovery_ledger_incomplete"
    assert interaction.allowed_decisions == (
        "confirm_succeeded",
        "mark_failed",
        "cancel",
    )


@pytest.mark.asyncio
async def test_worker_restart_reconciles_supported_tool_without_replaying_it():
    reconcilable = READ_TOOL.model_copy(update={"supports_reconciliation": True})
    dispatched = asyncio.Event()
    never_finish = asyncio.Event()

    async def interrupted_handler(call, context):
        del call, context
        dispatched.set()
        await never_finish.wait()

    runtime, handle, loop, _ = await setup_loop(
        ScriptedModelProvider(
            (ScriptedModelStep(events=(completed(calls=(tool_call(),)),)),)
        ),
        tools=(reconcilable,),
        handlers={"read_value": interrupted_handler},
    )
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(dispatched.wait(), timeout=1)
    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution

    class RecoveryExecutor:
        def __init__(self):
            self.reconciled = []
            self.executed = 0

        async def execute(self, call, context):
            del call, context
            self.executed += 1
            raise AssertionError("recovery must not replay the tool")

        async def reconcile(self, operation_id, context):
            del context
            self.reconciled.append(operation_id)
            return ReconcileResult(
                operation_id=operation_id,
                state=ReconcileState.SUCCEEDED,
                result=ToolExecutionResult(
                    tool_call_id="call_1",
                    operation_id=operation_id,
                    content=(TextBlock(text="recovered result"),),
                ),
            )

    recovery_executor = RecoveryExecutor()
    recovered_loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, ScriptedModelProvider(
            (ScriptedModelStep(events=(completed("done after recovery"),)),)
        )),
        tool_catalog=InMemoryToolCatalog((reconcilable,)),
        tool_executor=recovery_executor,
        expected_resolved_spec_hash="sha256:agent",
    )

    recovered = await recovered_loop.recover_interrupted(handle.run_id, CONTEXT)

    assert recovered is not None
    assert recovered.state == RunState.COMPLETED
    assert len(recovery_executor.reconciled) == 1
    assert recovery_executor.executed == 0


@pytest.mark.asyncio
async def test_tool_selection_preparation_runs_in_parallel_with_memory_recall():
    selection_started = asyncio.Event()
    recall_started = asyncio.Event()

    class CoordinatedSelection(RecentToolSelectionPolicy):
        async def prepare(self, context):
            selection_started.set()
            await asyncio.wait_for(recall_started.wait(), timeout=1)
            await super().prepare(context)

    class CoordinatedRecallQuery:
        async def generate(self, user_input, *, run_id):
            from sagents.v2.model.recovery_scope import reserve_additional_request

            del user_input, run_id
            await asyncio.sleep(0)
            assert selection_started.is_set()
            await reserve_additional_request(
                "compatibility", purpose="memory_recall_query"
            )
            recall_started.set()
            return "current task"

    memory_tool = ToolDefinition(
        name="search_memory",
        description="search memory",
        input_schema={"type": "object"},
        side_effect_level=SideEffectLevel.READ,
    )
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(READ_TOOL, memory_tool),
        handlers={"read_value": tool_handler, "search_memory": tool_handler},
        tool_selection_policy=CoordinatedSelection({"max_visible_tools": 2}),
        automatic_memory_recall=True,
        memory_recall_query_generator=CoordinatedRecallQuery(),
    )

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    assert selection_started.is_set() and recall_started.is_set()
    events = await runtime.session_store.read_events(handle.run_id)
    assert any(event.type == "step.retry_scheduled" for event in events)


@pytest.mark.asyncio
async def test_large_catalog_is_bounded_and_expansion_changes_the_next_request():
    expand = ToolDefinition(
        name="tool_expand_tools",
        description="activate exact tool names",
        input_schema={
            "type": "object",
            "properties": {
                "tool_names": {
                    "type": "array",
                    "items": {"type": "string"},
                }
            },
            "required": ["tool_names"],
        },
    )
    alpha = ToolDefinition(name="alpha", description="alpha", input_schema={})
    beta = ToolDefinition(name="beta", description="beta", input_schema={})
    target = ToolDefinition(
        name="zzz_target", description="hidden target", input_schema={}
    )
    policy = LexicalToolSelectionPolicy(
        {
            "direct_tool_count_threshold": 0,
            "max_visible_tools": 2,
            "candidate_top_k": 2,
            "expansion_batch_limit": 1,
            "max_expanded_tools_per_run": 1,
            "always_visible_tools": ["tool_expand_tools"],
        }
    )

    def initial_request(request):
        names = [tool.name for tool in request.tools]
        assert names == ["alpha", "tool_expand_tools"]
        assert "zzz_target" not in names
        assert request.metadata["tool_selection"]["hidden_index_count"] == 2
        assert any(
            message.metadata.get("runtime_tool_index") for message in request.messages
        )

    def expanded_request(request):
        assert "zzz_target" in [tool.name for tool in request.tools]
        assert request.metadata["tool_selection"]["expanded_tools"] == ("zzz_target",)

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                assertion=initial_request,
                events=(
                    completed(
                        calls=(
                            ModelToolCall(
                                tool_call_id="call_expand",
                                name="tool_expand_tools",
                                arguments={"tool_names": ["zzz_target"]},
                            ),
                        )
                    ),
                ),
            ),
            ScriptedModelStep(
                assertion=expanded_request,
                events=(completed("expanded"),),
            ),
        )
    )
    tools = (expand, alpha, beta, target)
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=tools,
        handlers={tool.name: tool_handler for tool in tools},
        tool_selection_policy=policy,
    )

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED


@pytest.mark.parametrize("worker_restart", [False, True])
async def test_invalid_deferred_call_exposes_schema_without_replaying_siblings(worker_restart):
    expand = ToolDefinition(name="tool_expand_tools", description="expand", input_schema={})
    target = READ_TOOL.with_deferred_loading()
    sibling = target.model_copy(update={"name": "other_read"})
    calls = (
        tool_call(arguments={"wrong_key": "answer"}),
        ModelToolCall(tool_call_id="valid", name=sibling.name, arguments={"key": "other"}),
    )
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed(calls=calls),)),
        ScriptedModelStep(events=(completed(calls=(
            ModelToolCall(tool_call_id="corrected", name=target.name, arguments={"key": "answer"}),
        )),)),
        ScriptedModelStep(events=(completed(),)),
    ))
    runtime, handle, loop, executor = await setup_loop(
        model, tools=(expand, target, sibling),
        handlers={target.name: tool_handler, sibling.name: tool_handler},
    )
    if worker_restart:
        class ProcessLost(BaseException):
            pass

        commit_result = loop._commit_tool_result

        async def crash_after_failure(*args, **kwargs):
            run, result = await commit_result(*args, **kwargs)
            if result.error is not None:
                raise ProcessLost()
            return run, result

        loop._commit_tool_result = crash_after_failure
        with pytest.raises(ProcessLost):
            await loop.execute(handle.run_id, CONTEXT)
        loop = AgentLoopEngine(
            runtime=runtime, model=cast(ModelProvider, model),
            tool_catalog=loop.tool_catalog, tool_executor=executor,
        )
        result = await loop.recover_interrupted(handle.run_id, CONTEXT)
    else:
        result = await loop.execute(handle.run_id, CONTEXT)

    assert result is not None and result.state == RunState.COMPLETED
    assert [tool.name for tool in model.requests[0].tools] == [expand.name]
    assert {tool.name for tool in model.requests[1].tools} == {expand.name, target.name}
    assert model.requests[1].metadata["tool_selection"]["expanded_tools"] == (target.name,)
    assert [call.tool_call_id for call in executor.calls] == ["valid", "corrected"]
    events = await runtime.session_store.read_events(handle.run_id)
    assert [event.data.tool_call_id for event in events if event.type == "tool.call.failed"] == ["call_1"]


@pytest.mark.asyncio
async def test_plan_invocation_keeps_the_agent_tool_catalog_visible():
    def assert_all_tools_visible(request):
        assert [tool.name for tool in request.tools] == [
            "read_value",
            "write_value",
        ]

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                assertion=assert_all_tools_visible,
                events=(completed(calls=(tool_call("read_value"),)),),
            ),
            ScriptedModelStep(events=(completed("inspected"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        tools=(READ_TOOL, WRITE_TOOL),
        invocation_mode="plan",
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert [call.tool_name for call in executor.calls] == ["read_value"]
    assert executor._results == {}
    assert executor._call_fingerprints == {}


@pytest.mark.asyncio
async def test_model_request_localizes_builtin_tool_metadata():
    tool = ToolDefinition(
        name="file_read",
        description="Read text file within a line range.",
        input_schema={
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
            "additionalProperties": False,
        },
    )
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("已完成"),)),))
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(tool,),
        handlers={"file_read": tool_handler},
        response_language="zh-CN",
    )

    await loop.execute(handle.run_id, CONTEXT)

    projected = model.requests[0].tools[0]
    assert projected.description.startswith("读取文本文件")
    assert projected.input_schema["properties"]["file_path"]["description"] == (
        "文件虚拟路径"
    )


class SignalSequence:
    def __init__(self, *values: ContinuationSignals):
        self.values = list(values)

    def __call__(self, run_id: str) -> ContinuationSignals:
        assert run_id
        return self.values.pop(0) if self.values else ContinuationSignals()


@pytest.mark.asyncio
async def test_text_reasoning_stream_completes_with_canonical_event_lifecycles():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(
                        kind=ModelEventKind.REASONING_DELTA, delta="think"
                    ),
                    ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="hel"),
                    ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="lo"),
                    completed("hello"),
                )
            ),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]

    assert result.state == RunState.COMPLETED
    assert types[:5] == [
        "run.accepted",
        "run.queued",
        "message.completed",
        "run.started",
        "turn.started",
    ]
    assert "reasoning.started" in types
    assert "reasoning.delta" in types
    assert types.count("message.delta") == 1
    assert (
        next(cast(ItemEventData, event.data).delta for event in events if event.type == "message.delta")
        == "hello"
    )
    assert "message.completed" in types
    assert "continuation.decided" in types
    assert types[-3:] == ["step.completed", "turn.completed", "run.completed"]
    assert [event.run_sequence for event in events] == list(range(1, len(events) + 1))


@pytest.mark.asyncio
async def test_explicit_task_done_signal_completes_and_is_recorded():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("All requested work is done."),)),)
    )
    signals = SignalSequence(ContinuationSignals(explicit_status="task_done"))
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_signal_provider=signals
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    decisions = [event for event in events if event.type == "continuation.decided"]

    assert result.state == RunState.COMPLETED
    assert cast(ContinuationEventData, decisions[-1].data).action == "complete_run"
    assert cast(ContinuationEventData, decisions[-1].data).reason_code == "status.complete"


@pytest.mark.asyncio
async def test_continue_work_signal_is_one_step_and_then_final_text_completes():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("Still working."),)),
            ScriptedModelStep(events=(completed("Now complete."),)),
        )
    )
    signals = SignalSequence(ContinuationSignals(explicit_status="continue_work"))
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_signal_provider=signals
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    reasons = [
        cast(ContinuationEventData, event.data).reason_code
        for event in events
        if event.type == "continuation.decided"
    ]

    assert result.state == RunState.COMPLETED
    assert len(model.requests) == 2
    assert reasons == ["status.continue", "text.final"]


@pytest.mark.asyncio
async def test_need_user_input_signal_finishes_and_next_run_receives_canonical_input():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("Which target should I use?"),)),
            ScriptedModelStep(events=(completed("Deployed to staging."),)),
        )
    )
    signals = SignalSequence(
        ContinuationSignals(
            explicit_status="need_user_input",
            explicit_status_note="Choose production or staging.",
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_signal_provider=signals
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    events = await runtime.session_store.read_events(handle.run_id)
    assert not any(event.type in {"run.suspended", "interaction.requested"} for event in events)
    next_run = await runtime.start_run(StartRun(
        session_id=handle.session_id, agent_id="agent_test",
        input=(InputItem(role="user", content=(TextBlock(text="Use staging."),)),),
        resolved_spec_hash="sha256:agent", idempotency_key="submit-target",
    ), CONTEXT)
    completed_run = await loop.execute(next_run.run_id, CONTEXT)
    assert completed_run.state == RunState.COMPLETED
    assert model.requests[1].messages[-1].content == (TextBlock(text="Use staging."),)


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_restart", [False, True])
async def test_validated_questionnaire_result_completes_without_calling_judge(
    worker_restart,
):
    questionnaire_tool = ToolDefinition(
        name="questionnaire_async",
        description="Ask the user a structured question.",
        input_schema={"type": "object", "properties": {}},
    )

    async def questionnaire_handler(call, context):
        del context
        return ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=(
                JsonBlock(
                    value={
                        "success": True,
                        "status": "awaiting_user_input",
                        "validation_passed": True,
                        "title": "Choose a target",
                        "questions": [
                            {
                                "id": "target",
                                "type": "single",
                                "title": "Where should I deploy?",
                                "options": ["staging", "production"],
                            }
                        ],
                        "should_end": True,
                    }
                ),
            ),
        )

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    completed(
                        "Choose a deployment target.",
                        calls=(tool_call("questionnaire_async", {}),),
                    ),
                )
            ),
        )
    )
    judge = ScriptedModelProvider(())
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge)))
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(questionnaire_tool,),
        handlers={"questionnaire_async": questionnaire_handler},
        continuation_policy=policy,
    )

    if worker_restart:

        class ProcessLost(BaseException):
            pass

        commit_result = loop._commit_tool_result

        async def crash_after_saved_result(*args, **kwargs):
            await commit_result(*args, **kwargs)
            raise ProcessLost()

        loop._commit_tool_result = crash_after_saved_result
        with pytest.raises(ProcessLost):
            await loop.execute(handle.run_id, CONTEXT)
        recovered_loop = AgentLoopEngine(
            runtime=runtime,
            model=cast(ModelProvider, model),
            tool_catalog=loop.tool_catalog,
            tool_executor=loop.tool_executor,
            continuation_policy=policy,
        )
        result = await recovered_loop.recover_interrupted(handle.run_id, CONTEXT)
    else:
        result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    decision = next(event for event in events if event.type == "continuation.decided")

    assert cast('RunSnapshot', result).state == RunState.COMPLETED
    assert cast(ContinuationEventData, decision.data).reason_code == "tool.questionnaire_ready"
    assert cast(ContinuationEventData, decision.data).details["source"] == "questionnaire_async"
    assert not any(event.type == "interaction.requested" for event in events)
    assert judge.requests == []


@pytest.mark.asyncio
async def test_empty_recovery_reply_reasks_instead_of_failing_the_run():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("Which target should I use?"),)),)
    )
    signals = SignalSequence(
        ContinuationSignals(
            explicit_status="need_user_input",
            interaction=InteractionDraft(
                interaction_type="loop_recovery", allowed_decisions=("submit", "cancel"),
                payload={"prompt": "Provide recovery guidance."},
            ),
            explicit_status_note="Choose production or staging.",
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_signal_provider=signals, response_language="zh-CN"
    )
    first = await loop.execute(handle.run_id, CONTEXT)
    first_suspension = await runtime.session_store.get_suspension(cast(str, first.suspension_id))
    first_interaction = await runtime.session_store.get_interaction(
        cast(str, first_suspension.interaction_id)
    )
    await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=first_suspension.suspension_id,
            interaction_id=first_interaction.interaction_id,
            expected_revision=first.revision,
            expected_suspension_revision=first_suspension.expected_revision,
            expected_interaction_revision=first_interaction.expected_revision,
            decision="submit",
            payload={},
            idempotency_key="submit-empty-target",
        ),
        CONTEXT,
    )

    second = await loop.resume(handle.run_id, CONTEXT)
    second_suspension = await runtime.session_store.get_suspension(cast(str, second.suspension_id))
    second_interaction = await runtime.session_store.get_interaction(
        cast(str, second_suspension.interaction_id)
    )

    assert second.state == RunState.SUSPENDED
    assert second_interaction.interaction_id != first_interaction.interaction_id
    assert second_interaction.payload["reason_code"] == "interaction.input_required"
    assert second_interaction.payload["language"] == "zh"
    assert second_interaction.payload["questions"]


@pytest.mark.asyncio
async def test_blocked_signal_finishes_and_releases_session():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("Repository access is required."),)),)
    )
    signals = SignalSequence(
        ContinuationSignals(
            explicit_status="blocked",
            explicit_status_note="Grant repository access, then continue.",
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_signal_provider=signals
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    decision = next(event for event in events if event.type == "continuation.decided")
    assert result.state == RunState.COMPLETED
    assert not any(event.type in {"run.suspended", "interaction.requested"} for event in events)
    assert cast(ContinuationEventData, decision.data).reason_code == "status.blocked"
    assert cast(ContinuationEventData, decision.data).details["completion_status"] == "blocked"
    next_run = await runtime.start_run(StartRun(
        session_id=handle.session_id, agent_id="agent_test",
        input=(InputItem(role="user", content=(TextBlock(text="Access granted."),)),),
        resolved_spec_hash="sha256:agent", idempotency_key="continue-after-blocked",
    ), CONTEXT)
    assert next_run.state == RunState.QUEUED


@pytest.mark.asyncio
async def test_failed_explicit_status_requests_recovery_guidance():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("The operation failed."),)),)
    )
    signals = SignalSequence(ContinuationSignals(explicit_status="failed"))
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_signal_provider=signals
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)

    assert result.state == RunState.SUSPENDED
    assert events[-1].type == "run.suspended"
    suspension = await runtime.session_store.get_suspension(cast(str, result.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    assert interaction.payload["reason_code"] == "status.failed"
    assert interaction.payload["questions"]


@pytest.mark.asyncio
async def test_recovery_questionnaire_uses_run_response_language():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("操作未能完成。"),)),)
    )
    signals = SignalSequence(ContinuationSignals(explicit_status="failed"))
    runtime, handle, loop, _ = await setup_loop(
        model,
        continuation_signal_provider=signals,
        response_language="zh-CN",
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    suspension = await runtime.session_store.get_suspension(cast(str, result.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))

    assert interaction.payload["language"] == "zh"
    assert interaction.payload["title"] == "Agent 需要你的引导"
    assert interaction.payload["questions"][0]["title"] == "接下来应该怎么做？"


@pytest.mark.asyncio
async def test_judge_receives_the_same_reduced_trace_as_the_answering_model():
    from sagents.v2.context import ContextProjection, DefaultContextAssembler

    class Reducer:
        calls = 0

        async def reduce(self, messages, budget=None, *, scope=None):
            self.calls += 1
            if not any(item.role == "tool" for item in messages):
                return ContextProjection(messages=messages, source_message_count=len(messages))
            summary = ModelMessage(
                role="system", metadata={"context_summary": True},
                content=(TextBlock(text="<conversation_summary>Read confirmed</conversation_summary>"),),
            )
            return ContextProjection(
                messages=(summary, messages[0]), source_message_count=len(messages),
                historical_messages=messages[1:],
            )

    reducer = Reducer()
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed(calls=(tool_call(),)),)),
        ScriptedModelStep(events=(completed("Delivered."),)),
    ))
    judge = ScriptedModelProvider((ScriptedModelStep(events=(
        completed('{"decision":"completed","reason":"Verified"}'),
    )),))
    runtime, handle, loop, _ = await setup_loop(
        model, context_assembler=DefaultContextAssembler(reducer=reducer),
        continuation_policy=LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge))),
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert reducer.calls == len(model.requests) == 2
    assert len(judge.requests) == 1
    system, user = judge.requests[0].messages
    assert (system.role, user.role) == ("system", "user")
    body = user.content[0].text
    assert "<history_summary>\nRead confirmed\n</history_summary>" in body
    assert body.count("do task") == body.count("Delivered.") == 1
    assert "tool:" not in body


@pytest.mark.asyncio
async def test_judge_usage_and_metadata_are_committed_to_run_events():
    judge_usage = UsageSummary(
        reported=True, input_tokens=13, output_tokens=4, cached_input_tokens=3,
        reasoning_tokens=2, cost=0.125, models=("judge-model",),
        provider_usage={"input_tokens_details": {"cache_write_tokens": 8}, "cost": 0.125},
    )
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("The report is ready."),)),)
    )
    judge = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(
                        kind=ModelEventKind.COMPLETED,
                        response=ModelResponse(
                            response_id="judge_response",
                            text='{"decision":"completed","reason":"Verified"}',
                            finish_reason="stop",
                            usage=judge_usage,
                        ),
                    ),
                )
            ),
        )
    )
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge)))
    runtime, handle, loop, _ = await setup_loop(
        model,
        continuation_policy=policy,
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    decision = next(event for event in events if event.type == "continuation.decided")
    usage = [cast(UsageEventData, event.data).usage for event in events if event.type == "usage.recorded"]

    assert result.state == RunState.COMPLETED
    assert cast(ContinuationEventData, decision.data).reason_code == "judge.completed"
    assert cast(ContinuationEventData, decision.data).details == {
        "policy": "llm_judge",
        "implementation": "v1",
        "judge_usage_coverage": {
            "attempted": 1, "reported": 1, "unreported": 0,
            "unknown_cost_attempts": 0, "known_cost_subtotal": 0.125,
        },
    }
    assert [(value.input_tokens, value.output_tokens) for value in usage] == [
        (5, 2),
        (13, 4),
    ]
    assert usage[-1] == judge_usage


@pytest.mark.asyncio
async def test_judge_repair_records_final_missing_usage_once():
    known = UsageSummary(reported=True, input_tokens=13, cost=0.125)
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("Delivered."),)),))
    judge = ScriptedModelProvider(tuple(
        ScriptedModelStep(events=(ModelStreamEvent(
            kind=ModelEventKind.COMPLETED,
            response=ModelResponse(response_id=key, text=text, finish_reason="stop", usage=usage),
        ),))
        for key, text, usage in (
            ("first", "not json", known),
            ("last", '{"decision":"completed","reason":"Verified"}', UsageSummary()),
        )
    ))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge)))
    runtime, handle, loop, _ = await setup_loop(model, continuation_policy=policy)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    events = await runtime.session_store.read_events(handle.run_id)
    usage = [e.data.usage for e in events if e.type == "usage.recorded"]
    assert usage[1:] == [known, UsageSummary()]
    details = next(e.data.details for e in events if e.type == "continuation.decided")
    assert details["judge_usage_coverage"]["unreported"] == 1


@pytest.mark.parametrize("verdict", ["need_user_input", "blocked", "questionnaire"])
@pytest.mark.asyncio
async def test_judge_waiting_verdict_completes_and_allows_next_run(verdict):
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("Deployment requires access to the target."),)),)
    )
    judge = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    completed(
                        f'{{"decision":"{verdict}",'
                        '"reason":"A deployment target is required."}'
                    ),
                )
            ),
        )
    )
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge)))
    questionnaire = InteractionDraft(
        interaction_type="questionnaire",
        allowed_decisions=("submit",),
        payload={"title": "Target", "questions": [{"id": "target", "title": "Target?"}]},
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        continuation_policy=policy,
        continuation_signal_provider=(
            (lambda run_id: ContinuationSignals(interaction=questionnaire))
            if verdict == "questionnaire" else None
        ),
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    decision = next(event for event in events if event.type == "continuation.decided")

    assert result.state == RunState.COMPLETED
    assert cast(ContinuationEventData, decision.data).action == "complete_run"
    if verdict == "questionnaire":
        assert cast(ContinuationEventData, decision.data).reason_code == "questionnaire.ready"
        assert cast(ContinuationEventData, decision.data).details["questionnaire"] == questionnaire.payload
        assert judge.requests == []
    else:
        assert cast(ContinuationEventData, decision.data).reason_code == f"judge.{verdict}"
        assert cast(ContinuationEventData, decision.data).details["completion_status"] == verdict
    assert not any(event.type == "run.suspended" for event in events)

    assert not any(event.type == "interaction.requested" for event in events)
    next_handle = await runtime.start_run(
        StartRun(
            agent_id="agent_test",
            session_id=handle.session_id,
            input=(InputItem(role="user", content=(TextBlock(text="Access is fixed; continue."),)),),
            resolved_spec_hash="sha256:agent",
            idempotency_key="start_after_waiting_verdict",
        ),
        CONTEXT,
    )
    assert next_handle.state == RunState.QUEUED
    assert next_handle.session_id == handle.session_id


@pytest.mark.asyncio
async def test_openui_parser_feedback_reaches_the_next_model_request():
    from unittest.mock import AsyncMock
    from app.v2.desktop.backend.openui import OpenUiParser
    from app.v2.desktop.backend.openui_completion import OpenUiOutputChecker
    from sagents.v2.agent.policy.output_self_check import OutputSelfCheckPolicy

    bad = '```openui\nroot = Deck("Deck", [Slide("Cover", [Text("A"), Text("B")], "cover")])\n```'
    good = bad.replace(', Text("B")', "")

    def assert_repair_request(request):
        guidance = request.messages[-1]
        assert guidance.metadata["runtime_continuation_guidance"]
        assert "[output.self_check]" in guidance.content[0].text
        assert "cover allows at most 1, got 2" in guidance.content[0].text
        assert request.tool_choice == "auto"

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed(bad),)),
            ScriptedModelStep(
                assertion=assert_repair_request, events=(completed(good),)
            ),
        )
    )
    delegate = AsyncMock()
    delegate.decide.return_value = ContinuationDecision(
        action=ContinuationAction.COMPLETE_RUN,
        reason_code="judge.completed",
        reason="done",
    )
    parser = OpenUiParser()
    try:
        runtime, handle, loop, executor = await setup_loop(
            model,
            continuation_policy=OutputSelfCheckPolicy(
                delegate, OpenUiOutputChecker(parser)
            ),
        )
        result = await loop.execute(handle.run_id, CONTEXT)
        assert result.state == RunState.COMPLETED
        assert not executor.calls
        assert len(model.requests) == 2
    finally:
        await parser.close()


@pytest.mark.asyncio
async def test_judge_continue_persists_model_only_guidance(monkeypatch):
    from tests.sagents.v2.test_checkpoint_retention import capture_completion_checkpoints

    checkpoints = capture_completion_checkpoints(monkeypatch)
    def assert_first_request(request):
        assert request.tool_choice == "auto"

    def assert_auto_request(request):
        assert request.tool_choice == "auto"
        guidance = request.messages[-1].content[0].text
        assert "Continue because: Verification is still missing." in guidance

    def assert_after_tool_request(request):
        assert request.tool_choice == "auto"
        assert not request.messages[-1].metadata.get("runtime_continuation_guidance")
        guidance = [message for message in request.messages
                    if message.metadata.get("runtime_continuation_guidance")]
        assert len(guidance) == 1
        assert "Verification is still missing." in guidance[0].content[0].text

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                assertion=assert_first_request,
                events=(completed("I still need to verify the value."),),
            ),
            ScriptedModelStep(
                assertion=assert_auto_request,
                events=(completed("", calls=(tool_call(),)),),
            ),
            ScriptedModelStep(
                assertion=assert_after_tool_request,
                events=(completed("The verified value is 42."),),
            ),
        )
    )
    judge = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    completed(
                        '{"decision":"continue",'
                        '"reason":"Verification is still missing."}'
                    ),
                )
            ),
            ScriptedModelStep(
                events=(
                    completed(
                        '{"decision":"completed","reason":"Verification succeeded."}'
                    ),
                )
            ),
        )
    )
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge)))
    runtime, handle, loop, executor = await setup_loop(
        model,
        continuation_policy=policy,
    )

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    assert len(judge.requests) == 2
    from sagents.v2.contracts.events import ItemEventData
    from sagents.v2.contracts.items import Visibility
    from sagents.v2.context.session_history import SessionEventModelProjector
    from sagents.v2.interfaces.protocols.ag_ui import AgUiProtocolAdapter

    events = await runtime.session_store.read_events(handle.run_id)
    hidden = [event for event in events
              if isinstance(event.data, ItemEventData) and event.data.item
              and event.data.item.visibility == Visibility.MODEL_VISIBLE]
    assert len(hidden) == 1
    assert hidden[0].data.item.data.metadata["runtime_continuation_guidance"]
    rebuilt = SessionEventModelProjector().project(events)
    persisted = [message for message in rebuilt
                 if message.metadata.get("runtime_continuation_guidance")]
    assert len(persisted) == 1
    assert result.checkpoint_id is None
    checkpoint = checkpoints[handle.run_id]
    through_checkpoint = tuple(event for event in events
                               if event.run_sequence <= checkpoint.run_sequence)
    assert digest_ledger(SessionEventModelProjector().project(through_checkpoint)) == checkpoint.state["ledger_digest"]
    assert AgUiProtocolAdapter().translate(hidden[0]).frames == ()


@pytest.mark.asyncio
async def test_persisted_judge_guidance_survives_worker_restart_without_duplication(monkeypatch):
    judge = ScriptedModelProvider((ScriptedModelStep(events=(completed(
        '{"decision":"continue","reason":"Verification is still missing."}'
    ),)),))
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed("Checking next."),)),
        ScriptedModelStep(events=(), error=RuntimeErrorInfo(
            code="model.provider_transient", category=ErrorCategory.PROVIDER_TRANSIENT,
            message="offline", retryable=True,
        )),
    ))
    runtime, handle, loop, _ = await setup_loop(
        model, continuation_policy=LLMJudgeContinuationPolicy(LLMContinuationJudge(judge)),
    )
    waiting = asyncio.Event()

    async def wait(run_id, delay, *, transient):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "_wait_for_model_retry", wait)
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    def assert_guidance(request):
        guidance = [message for message in request.messages
                    if message.metadata.get("runtime_continuation_guidance")]
        assert len(guidance) == 1
        assert "Verification is still missing." in guidance[0].content[0].text

    recovered_model = ScriptedModelProvider((ScriptedModelStep(
        assertion=assert_guidance, events=(completed("Verified."),),
    ),))
    recovered = AgentLoopEngine(
        runtime=runtime, model=recovered_model,
        tool_catalog=InMemoryToolCatalog(()), tool_executor=InMemoryToolExecutor({}, {}),
    )

    async def no_wait(run_id, delay, *, transient):
        pass

    monkeypatch.setattr(recovered, "_wait_for_model_retry", no_wait)
    result = await recovered.recover_interrupted(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    events = await runtime.session_store.read_events(handle.run_id)
    assert sum(
        isinstance(event.data, ItemEventData) and event.data.item is not None
        and isinstance(event.data.item.data, MessageItemData)
        and bool(event.data.item.data.metadata.get("runtime_continuation_guidance"))
        for event in events
    ) == 1


@pytest.mark.asyncio
async def test_invalid_judge_output_does_not_leak_parser_error_into_next_request():
    def assert_auto_request(request):
        assert request.tool_choice == "auto"
        assert all(
            not message.metadata.get("runtime_continuation_guidance")
            for message in request.messages
        )

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("The first answer is ready."),)),
            ScriptedModelStep(
                assertion=assert_auto_request,
                events=(completed("", calls=(tool_call(),)),),
            ),
            ScriptedModelStep(events=(completed("The verified answer is ready."),)),
        )
    )
    judge = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed(""),)),
            ScriptedModelStep(
                events=(
                    completed(
                        '{"decision":"completed","reason":"Verification succeeded."}'
                    ),
                )
            ),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        continuation_policy=LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge))),
    )

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == 0
    assert len(judge.requests) == 2
    assert any(m.metadata.get("runtime_continuation_guidance") for m in judge.requests[1].messages)
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_typed_flow_boundary_completes_node_without_finish_reason_inference():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("Node output is ready."),)),)
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        flow_boundary="complete_node",
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    decision = next(event for event in events if event.type == "continuation.decided")

    assert result.state == RunState.COMPLETED
    assert cast(ContinuationEventData, decision.data).action == "complete_turn"
    assert cast(ContinuationEventData, decision.data).reason_code == "flow.node_complete"


@pytest.mark.asyncio
async def test_continue_node_flow_boundary_is_consumed_once():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("Continue the node."),)),
            ScriptedModelStep(events=(completed("Node is now complete."),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        flow_boundary="continue_node",
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    reasons = [
        cast(ContinuationEventData, event.data).reason_code
        for event in events
        if event.type == "continuation.decided"
    ]

    assert result.state == RunState.COMPLETED
    assert reasons == ["flow.node_continue", "text.final"]
    assert len(model.requests) == 2


@pytest.mark.asyncio
async def test_flow_boundary_survives_tool_dispatch_until_node_output_is_ready():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("read_value"),)),)
            ),
            ScriptedModelStep(events=(completed("Node output: 42"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        flow_boundary="complete_node",
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    reasons = [
        cast(ContinuationEventData, event.data).reason_code
        for event in events
        if event.type == "continuation.decided"
    ]

    assert result.state == RunState.COMPLETED
    assert reasons == ["tool.pending", "flow.node_complete"]
    assert len(executor.calls) == 1
    assert len(model.requests) == 2


@pytest.mark.asyncio
async def test_text_stream_preserves_markdown_whitespace_between_deltas():
    chunks = ("已完成。", "\n\n", "## ", "实时标题", "\n\n", "- ", "列表项")
    markdown = "".join(chunks)
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    *(
                        ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta=chunk)
                        for chunk in chunks
                    ),
                    completed(markdown),
                )
            ),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)

    await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    streamed = "".join(
        event.data.delta
        for event in events
        if event.type == "message.delta"
        and isinstance(event.data, ItemEventData)
        and isinstance(event.data.delta, str)
    )

    assert streamed == markdown


@pytest.mark.asyncio
async def test_run_config_output_and_deadline_budgets_are_enforced_by_loop():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("otherwise final"),)),)
    )
    runtime, handle, loop, _ = await setup_loop(model, max_output_tokens=321)
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert model.requests[0].max_output_tokens == 321
    model = ScriptedModelProvider(())
    runtime, handle, loop, _ = await setup_loop(
        model, max_output_tokens=321, deadline_seconds=1,
        clock=lambda: datetime.now(timezone.utc) + timedelta(hours=1),
    )
    run = await loop.execute(handle.run_id, CONTEXT)
    assert not model.requests
    assert run.state == RunState.FAILED
    assert cast(RuntimeErrorInfo, (await runtime.get_run_result(run.run_id)).error).code == "budget.deadline"


@pytest.mark.asyncio
async def test_model_call_to_unavailable_tool_returns_feedback_without_execution():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    completed(
                        "",
                        calls=(
                            ModelToolCall(
                                tool_call_id="missing", name="not_enabled", arguments={}
                            ),
                        ),
                    ),
                )
            ),
            ScriptedModelStep(events=(completed("corrected"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model, tools=(READ_TOOL,))
    run = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    assert run.state == RunState.COMPLETED
    assert executor.calls == []
    assert not any(e.type == "interaction.requested" for e in events)
    assert not any(e.type == "tool.call.started" for e in events)
    assert "read_value" in str(model.requests[1].messages[-1].content)
    assert "not_enabled" in str(model.requests[1].messages[-1].content)


@pytest.mark.asyncio
async def test_allowed_read_tool_executes_then_result_is_in_next_model_request():
    call = tool_call()

    def assert_second_request(request):
        assert request.messages[-2].role == "assistant"
        assert request.messages[-2].tool_calls[0].tool_call_id == "call_1"
        assert request.messages[-1].role == "tool"
        assert request.messages[-1].tool_call_id == "call_1"
        assert request.messages[-1].content[0].text == "42"

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(call,)),)),
            ScriptedModelStep(
                events=(completed("the answer is 42"),),
                assertion=assert_second_request,
            ),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model)
    result = await loop.execute(handle.run_id, CONTEXT)
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]

    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    expected = [
        "tool.call.proposed",
        "policy.decision.recorded",
        "tool.call.dispatching",
        "tool.call.started",
        "tool.call.succeeded",
    ]
    positions = [types.index(value) for value in expected]
    assert positions == sorted(positions)
    assert len(model.requests) == 2


@pytest.mark.asyncio
async def test_write_tool_suspends_before_dispatch_and_approval_resumes_once():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(events=(completed("written"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model)
    suspended = await loop.execute(handle.run_id, CONTEXT)
    events_before = await runtime.session_store.read_events(handle.run_id)

    assert suspended.state == RunState.SUSPENDED
    assert suspended.suspension_id is not None
    assert suspended.checkpoint_id is not None
    assert executor.calls == []
    types_before = [event.type for event in events_before]
    assert "tool.call.awaiting_approval" in types_before
    assert "tool.call.dispatching" not in types_before
    assert types_before[-3:] == [
        "interaction.requested",
        "checkpoint.committed",
        "run.suspended",
    ]

    suspension = await runtime.session_store.get_suspension(suspended.suspension_id)
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    reply = await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision="approve_once",
            idempotency_key="approve_1",
        ),
        CONTEXT,
    )
    assert reply.decision == CommandDecision.ACCEPTED
    completed_run = await loop.resume(handle.run_id, CONTEXT)

    assert completed_run.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]
    assert types.index("interaction.resolved") < types.index("run.resumed")
    assert types.index("run.resumed") < types.index("tool.call.dispatching")
    assert types.count("tool.call.succeeded") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("feedback", ["", "请先补充测试方案，再提交计划。"])
async def test_declined_write_never_dispatches_and_model_receives_decline_result(
    feedback,
):
    def assert_decline(request):
        tool_result = request.messages[-1]
        assert tool_result.role == "tool"
        assert "declined" in tool_result.content[0].text
        if feedback:
            assert feedback in tool_result.content[1].text
        else:
            assert len(tool_result.content) == 1

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(
                events=(completed("not written"),), assertion=assert_decline
            ),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model)
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=0,
            expected_interaction_revision=0,
            decision="deny",
            payload={"text": feedback},
            idempotency_key="deny_1",
        ),
        CONTEXT,
    )
    result = await loop.resume(handle.run_id, CONTEXT)
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]
    assert result.state == RunState.COMPLETED
    assert executor.calls == []
    assert "tool.call.cancelled" in types
    assert "tool.call.dispatching" not in types
    if feedback:
        events = await runtime.session_store.read_events(handle.run_id)
        results = [
            event.data.item.data
            for event in events
            if event.type == "item.completed"
            and isinstance(event.data, ItemEventData)
            and event.data.item is not None
            and isinstance(event.data.item.data, ToolResultItemData)
        ]
        assert any(
            feedback in block.text
            for item in results
            for block in item.content
            if isinstance(block, TextBlock)
        )


@pytest.mark.asyncio
async def test_missing_actor_scope_denies_without_interaction_or_dispatch():
    restricted_context = RequestContext(
        actor=ActorRef(
            principal_id="user_2",
            principal_type=PrincipalType.USER,
            tenant_id="tenant_1",
        )
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(events=(completed("denied"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model, actor_context=restricted_context
    )
    result = await loop.execute(handle.run_id, restricted_context)
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]
    assert result.state == RunState.COMPLETED
    assert executor.calls == []
    assert "interaction.requested" not in types
    assert "tool.call.cancelled" in types


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "error_code"),
    [
        (
            ScriptedModelStep(
                events=(),
                error=RuntimeErrorInfo(
                    code="model.rate_limited",
                    category=ErrorCategory.RATE_LIMITED,
                    message="rate limited",
                    retryable=True,
                ),
            ),
            "model.rate_limited",
        ),
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="partial"),
                )
            ),
            "model.stream_incomplete",
        ),
    ],
)
async def test_model_failure_matrix_fails_without_blocking_session(
    step, error_code, monkeypatch
):
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)
    runtime, handle, loop, _ = await setup_loop(
        ScriptedModelProvider((step,) * 4), transient_retry_limit=3
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    assert result.state == RunState.FAILED
    assert events[-1].type == "run.failed"
    assert not any(event.type == "interaction.requested" for event in events)
    assert result.suspension_id is None
    error = cast(RunEventData, events[-1].data).error
    assert error.code == error_code
    assert (await runtime.session_store.get_session(handle.session_id)).active_serial_run_id is None


@pytest.mark.asyncio
async def test_empty_semantic_response_retries_transparently_before_suspending():
    empty = RuntimeErrorInfo(
        code="model.empty_semantic_response",
        category=ErrorCategory.PROVIDER_TRANSIENT,
        message=(
            "provider reported output tokens but returned no supported text, "
            "reasoning, or Tool call fields"
        ),
        retryable=True,
        safe_to_resume=True,
        metadata={"output_tokens": 1721},
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(), error=empty),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    assert len(model.requests) == 2
    events = await runtime.session_store.read_events(handle.run_id)
    retries = [event for event in events if event.type == "step.retry_scheduled"]
    assert len(retries) == 1
    assert cast(RuntimeErrorInfo, cast(RunEventData, retries[0].data).error).code == "model.empty_semantic_response"
    assert not any(event.type == "interaction.requested" for event in events)


@pytest.mark.asyncio
async def test_pre_stream_context_overflow_compresses_from_api_feedback():
    overflow = RuntimeErrorInfo(
        code="model.context_window_exceeded",
        category=ErrorCategory.VALIDATION,
        message="provider rejected the request context",
        retryable=True,
        safe_to_resume=True,
        metadata={"response_started": False},
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(), error=overflow),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )

    class HistoricalAssembler(DefaultContextAssembler):
        async def initial_ledger(self, command, *, run_id=None):
            return (
                ModelMessage(role="user", content=(TextBlock(text="old " * 2000),)),
                ModelMessage(role="assistant", content=(TextBlock(text="old answer"),)),
                *(await super().initial_ledger(command, run_id=run_id)),
            )

    assembler = HistoricalAssembler(budget=ContextBudget(max_input_tokens=8_000))
    runtime, handle, loop, _ = await setup_loop(model, context_assembler=assembler)

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    assert len(model.requests) == 2
    assert (
        model.requests[1].metadata["request_budget"]["accounting_method"]
        == "provider_reported"
    )
    assert sum(len(m.model_dump_json()) for m in model.requests[1].messages) < sum(
        len(m.model_dump_json()) for m in model.requests[0].messages
    )
    events = await runtime.session_store.read_events(handle.run_id)
    retries = [event for event in events if event.type == "step.retry_scheduled"]
    assert len(retries) == 1
    assert cast(RuntimeErrorInfo, cast(RunEventData, retries[0].data).error).code == "model.context_window_exceeded"


class BlockingModelProvider:
    def __init__(self):
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.requests = []
        self._release = asyncio.Event()

    async def _stream(self, request):
        self.requests.append(request)
        self.started.set()
        try:
            await self._release.wait()
            if False:
                yield completed()
        finally:
            self.closed.set()

    def stream(self, request):
        return self._stream(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["pause", "cancel"])
async def test_blocked_model_stream_observes_durable_control_without_a_delta(control):
    model = BlockingModelProvider()
    runtime, handle, loop, _ = await setup_loop(model)
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(model.started.wait(), timeout=1)
    current = await runtime.get_run(handle.run_id)
    if control == "pause":
        await runtime.pause_run(
            PauseRun(
                run_id=handle.run_id,
                expected_revision=current.revision,
                idempotency_key="pause-blocked-stream",
            ),
            CONTEXT,
        )
    else:
        await runtime.cancel_run(
            CancelRun(
                run_id=handle.run_id,
                expected_revision=current.revision,
                idempotency_key="cancel-blocked-stream",
            ),
            CONTEXT,
        )

    result = await asyncio.wait_for(execution, timeout=1)

    assert result.state == (
        RunState.SUSPENDED if control == "pause" else RunState.CANCELLED
    )
    assert model.closed.is_set()


@pytest.mark.asyncio
async def test_deadline_interrupts_a_blocked_model_stream():
    model = BlockingModelProvider()
    runtime, handle, loop, _ = await setup_loop(model, deadline_seconds=0.05)

    result = await asyncio.wait_for(loop.execute(handle.run_id, CONTEXT), timeout=1)

    assert result.state == RunState.FAILED
    assert model.closed.is_set()
    assert cast(RuntimeErrorInfo, (await runtime.get_run_result(result.run_id)).error).code == "budget.deadline"
    assert not any(event.type == "interaction.requested" for event in await runtime.session_store.read_events(result.run_id))


@pytest.mark.asyncio
async def test_cooperative_tool_is_cancelled_and_checkpointed_for_pause():
    started = asyncio.Event()
    cancelled = asyncio.Event()
    tool = ToolDefinition(
        name="cooperative_wait",
        description="wait cooperatively",
        input_schema={"type": "object"},
        side_effect_level=SideEffectLevel.READ,
        cancel_semantics=CancelSemantics.COOPERATIVE,
    )
    call = ModelToolCall(tool_call_id="call_cooperative", name=tool.name, arguments={})

    async def handler(tool_call, _context):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return ToolExecutionResult(
            tool_call_id=tool_call.tool_call_id,
            operation_id=tool_call.operation_id,
        )

    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(call,)),)),)
    )
    runtime, handle, loop, _ = await setup_loop(
        model, tools=(tool,), handlers={tool.name: handler}
    )
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(started.wait(), timeout=1)
    current = await runtime.get_run(handle.run_id)
    await runtime.pause_run(
        PauseRun(
            run_id=handle.run_id,
            expected_revision=current.revision,
            idempotency_key="pause-cooperative-tool",
        ),
        CONTEXT,
    )

    result = await asyncio.wait_for(execution, timeout=1)

    assert result.state == RunState.SUSPENDED
    assert cancelled.is_set()
    events = await runtime.session_store.read_events(handle.run_id)
    assert any(event.type == "tool.call.cancelled" for event in events)
    cancelled_item = next(
        event.data.item.data
        for event in events
        if isinstance(event.data, ItemEventData)
        and event.data.item is not None
        and isinstance(event.data.item.data, ToolResultItemData)
    )
    assert cancelled_item.metadata["cancellation_confirmed"] is True


@pytest.mark.asyncio
async def test_non_cancellable_tool_settles_before_pause_without_state_conflict():
    started = asyncio.Event()
    release = asyncio.Event()
    tool = ToolDefinition(
        name="non_cancellable_wait",
        description="wait until settled",
        input_schema={"type": "object"},
        side_effect_level=SideEffectLevel.READ,
        cancel_semantics=CancelSemantics.NOT_SUPPORTED,
    )
    call = ModelToolCall(
        tool_call_id="call_non_cancellable", name=tool.name, arguments={}
    )

    async def handler(tool_call, _context):
        started.set()
        await release.wait()
        return ToolExecutionResult(
            tool_call_id=tool_call.tool_call_id,
            operation_id=tool_call.operation_id,
            content=(TextBlock(text="settled"),),
        )

    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(call,)),)),)
    )
    runtime, handle, loop, _ = await setup_loop(
        model, tools=(tool,), handlers={tool.name: handler}
    )
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(started.wait(), timeout=1)
    current = await runtime.get_run(handle.run_id)
    await runtime.pause_run(
        PauseRun(
            run_id=handle.run_id,
            expected_revision=current.revision,
            idempotency_key="pause-non-cancellable-tool",
        ),
        CONTEXT,
    )
    await asyncio.sleep(0.15)
    assert not execution.done()
    release.set()

    result = await asyncio.wait_for(execution, timeout=1)

    assert result.state == RunState.SUSPENDED
    events = await runtime.session_store.read_events(handle.run_id)
    assert any(event.type == "tool.call.succeeded" for event in events)


@pytest.mark.asyncio
async def test_deadline_cooperatively_cancels_a_blocked_tool():
    started = asyncio.Event()
    cancelled = asyncio.Event()
    tool = ToolDefinition(
        name="deadline_wait",
        description="wait cooperatively",
        input_schema={"type": "object"},
        side_effect_level=SideEffectLevel.READ,
        cancel_semantics=CancelSemantics.COOPERATIVE,
    )
    call = ModelToolCall(tool_call_id="call_deadline", name=tool.name, arguments={})

    async def handler(tool_call, _context):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return ToolExecutionResult(
            tool_call_id=tool_call.tool_call_id,
            operation_id=tool_call.operation_id,
        )

    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(call,)),)),)
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(tool,),
        handlers={tool.name: handler},
        deadline_seconds=0.05,
    )

    result = await asyncio.wait_for(loop.execute(handle.run_id, CONTEXT), timeout=1)

    assert started.is_set() and cancelled.is_set()
    assert result.state == RunState.FAILED
    assert cast(RuntimeErrorInfo, (await runtime.get_run_result(result.run_id)).error).code == "budget.deadline"
    assert not any(event.type == "interaction.requested" for event in await runtime.session_store.read_events(result.run_id))


@pytest.mark.asyncio
async def test_repeated_empty_semantic_responses_explain_exhausted_retries():
    empty = RuntimeErrorInfo(
        code="model.empty_semantic_response",
        category=ErrorCategory.PROVIDER_TRANSIENT,
        message="provider returned token usage without semantic output",
        retryable=True,
        safe_to_resume=True,
        metadata={"output_tokens": 1721, "finish_reason": "stop"},
    )
    model = ScriptedModelProvider(
        tuple(ScriptedModelStep(events=(), error=empty) for _ in range(3))
    )
    runtime, handle, loop, _ = await setup_loop(model, response_language="zh")

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.FAILED
    assert len(model.requests) == 2
    events = await runtime.session_store.read_events(handle.run_id)
    error = cast(RunEventData, events[-1].data).error
    assert error.code == "model.empty_semantic_response"
    assert error.metadata["transparent_retries_exhausted"] == 1
    assert not any(event.type == "interaction.requested" for event in events)


@pytest.mark.asyncio
async def test_reasoning_only_response_does_not_pollute_next_model_request():
    def no_empty_assistant_messages(request):
        assert not any(
            message.role == "assistant"
            and not message.content
            and not message.tool_calls
            for message in request.messages
        )

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(
                        kind=ModelEventKind.COMPLETED,
                        response=ModelResponse(
                            response_id="reasoning_only",
                            reasoning="internal reasoning",
                            finish_reason="stop",
                            usage=UsageSummary(output_tokens=12),
                        ),
                    ),
                )
            ),
            ScriptedModelStep(
                assertion=no_empty_assistant_messages,
                events=(completed("done"),),
            ),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)

    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    rebuilt = await loop.ledger_rebuilder.rebuild(
        await runtime.session_store.get_start_command(handle.run_id),
        run_id=handle.run_id,
    )
    assert not any(
        message.role == "assistant" and not message.content and not message.tool_calls
        for message in rebuilt
    )


@pytest.mark.asyncio
async def test_automatic_memory_recall_failure_releases_session(
    monkeypatch,
):
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)

    class RecallQuery:
        async def generate(self, user_input, *, run_id):
            assert user_input == "do task"
            assert run_id
            return "current task"

    memory_tool = ToolDefinition(
        name="search_memory",
        description="search memory",
        input_schema={"type": "object"},
        side_effect_level=SideEffectLevel.READ,
    )
    failure = RuntimeErrorInfo(
        code="model.rate_limited",
        category=ErrorCategory.RATE_LIMITED,
        message="rate limited",
        retryable=True,
        safe_to_resume=True,
    )
    model = ScriptedModelProvider((ScriptedModelStep(events=(), error=failure),) * 4)
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(memory_tool,),
        handlers={"search_memory": tool_handler},
        automatic_memory_recall=True,
        memory_recall_query_generator=RecallQuery(),
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    assert result.suspension_id is None
    events = await runtime.session_store.read_events(handle.run_id)
    assert not any(event.type == "interaction.requested" for event in events)
    assert (await runtime.session_store.get_session(handle.session_id)).active_serial_run_id is None


@pytest.mark.asyncio
async def test_step_budget_requests_guidance_instead_of_looping_forever():
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),)
    )
    runtime, handle, loop, executor = await setup_loop(model, max_steps=1)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.SUSPENDED
    assert len(executor.calls) == 1
    suspension = await runtime.session_store.get_suspension(cast(str, result.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    assert interaction.payload["reason_code"] == "budget.max_steps"
    assert interaction.payload["reset_step_budget"] is True


class BlockingModel:
    def __init__(self):
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.requests = []

    async def capabilities(self, model_binding):
        return ModelCapabilities(
            supports_streaming=True,
            supports_tools=False,
            supports_parallel_tool_calls=False,
            supports_reasoning=False,
            supports_multimodal_input=False,
            supports_structured_output=False,
        )

    async def _stream(self, request):
        self.requests.append(request)
        yield ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="partial")
        self.blocked.set()
        await self.release.wait()
        yield completed("partial final")

    def stream(self, request):
        return self._stream(request)


@pytest.mark.asyncio
async def test_provider_stream_closes_even_when_final_batch_flush_fails(monkeypatch):
    class ClosingStream:
        def __init__(self):
            self.sent = False
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return completed("done")

        async def aclose(self):
            self.closed = True

    stream = ClosingStream()

    class ClosingModel:
        async def capabilities(self, model_binding):
            return ModelCapabilities(
                supports_streaming=True,
                supports_tools=False,
                supports_parallel_tool_calls=False,
                supports_reasoning=False,
                supports_multimodal_input=False,
                supports_structured_output=False,
            )

        def stream(self, request):
            return stream

    async def fail_flush(self):
        raise OSError("injected flush failure")

    monkeypatch.setattr(StreamEventBatcher, "flush", fail_flush)
    runtime, handle, loop, _ = await setup_loop(ClosingModel(), tools=(), handlers={})
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state in {RunState.FAILED, RunState.SUSPENDED}
    assert stream.closed is True


@pytest.mark.asyncio
async def test_pause_during_model_stream_commits_partial_as_suspended_not_final():
    model = BlockingModel()
    runtime, handle, loop, _ = await setup_loop(model, tools=(), handlers={})
    executing = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await model.blocked.wait()
    current = await runtime.get_run(handle.run_id)
    pause = await runtime.pause_run(
        PauseRun(
            run_id=handle.run_id,
            expected_revision=current.revision,
            idempotency_key="pause_1",
        ),
        CONTEXT,
    )
    assert pause.decision == CommandDecision.ACCEPTED
    model.release.set()
    suspended = await executing
    assert suspended.state == RunState.SUSPENDED
    events = await runtime.session_store.read_events(handle.run_id)
    completed_items = [
        event.data.item
        for event in events
        if event.type == "item.completed"
        and isinstance(event.data, ItemEventData)
        and event.data.item is not None
    ]
    assert len(completed_items) == 1
    assert completed_items[0].status == ItemStatus.SUSPENDED
    assert not any(
        event.type == "message.completed"
        and cast(ItemEventData, event.data).item is not None
        and cast(ItemSnapshot, cast(ItemEventData, event.data).item).data.kind == "message"
        and cast(MessageItemData, cast(ItemSnapshot, cast(ItemEventData, event.data).item).data).role == "assistant"
        for event in events
    )
    checkpoint = await runtime.session_store.get_latest_checkpoint(handle.run_id)
    state = AgentLoopCheckpointCodec.decode(checkpoint.state)
    assert state.retry_model_step is True


@pytest.mark.asyncio
async def test_manual_pause_at_safe_point_can_resume_same_run():
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    runtime, handle, loop, _ = await setup_loop(model)
    running = await runtime.start_execution(
        run_id=handle.run_id,
        expected_revision=0,
        context=CONTEXT,
        idempotency_key="start-execution",
    )
    await runtime.pause_run(
        PauseRun(
            run_id=handle.run_id,
            expected_revision=running.revision,
            idempotency_key="pause",
        ),
        CONTEXT,
    )
    # execute() refuses suspend_requested ownership; executor safe-point handling
    # is exercised by the streaming test above. Here create the durable pause via
    # a tiny checkpoint by using the engine's safe point helper.
    state = AgentLoopCheckpointState(
        turn_id="turn_1",
        step_number=1,
        messages=await loop.context_assembler.initial_ledger(
            await runtime.session_store.get_start_command(handle.run_id),
            run_id=handle.run_id,
        ),
    )
    suspended = await loop.commit_safe_point_suspension(
        await runtime.get_run(handle.run_id), state, CONTEXT
    )
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    receipt = await runtime.resume_run(
        ResumeRun(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            idempotency_key="resume",
        ),
        CONTEXT,
    )
    assert receipt.decision == CommandDecision.ACCEPTED
    result = await loop.resume(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED


@pytest.mark.asyncio
async def test_user_input_resume_rebuilds_ledger_from_events_not_checkpoint_messages():
    class AskThenComplete:
        def __init__(self):
            self.calls = 0

        async def decide(self, context):
            self.calls += 1
            if self.calls == 1:
                return ContinuationDecision(
                    action=ContinuationAction.REQUEST_INTERACTION,
                    reason_code="test.direction",
                    reason="ask for direction",
                    interaction=InteractionDraft(
                        interaction_type="direction",
                        allowed_decisions=("change_direction", "cancel"),
                    ),
                )
            return ContinuationDecision(
                action=ContinuationAction.COMPLETE_RUN,
                reason_code="test.done",
                reason="done",
            )

    runtime = ephemeral_runtime()
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("first answer"),)),
            ScriptedModelStep(events=(completed("revised answer"),)),
        )
    )
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog(()),
        tool_executor=InMemoryToolExecutor({}, {}),
        continuation_policy=AskThenComplete(),
    )
    handle = await runtime.start_run(
        StartRun(
            agent_id="agent_test",
            input=(InputItem(role="user", content=(TextBlock(text="do task"),)),),
            resolved_spec_hash="sha256:agent",
            idempotency_key="user-input-start",
        ),
        CONTEXT,
    )
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    checkpoint = await runtime.session_store.get_checkpoint(suspension.checkpoint_id)
    assert checkpoint.checkpoint_codec_version == "agent-loop/4"
    assert "messages" not in checkpoint.state

    await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision="change_direction",
            payload={"text": "take the safer route"},
            idempotency_key="direction",
        ),
        CONTEXT,
    )
    completed_run = await loop.resume(handle.run_id, CONTEXT)

    assert completed_run.state == RunState.COMPLETED
    request = model.requests[1]
    assert [message.role for message in request.messages] == [
        "user",
        "assistant",
        "user",
    ]
    assert request.messages[-1].content == (TextBlock(text="take the safer route"),)
    events = await runtime.session_store.read_events(handle.run_id)
    assert any(
        event.type == "message.completed"
        and event.interaction_id == interaction.interaction_id
        for event in events
    )


@pytest.mark.asyncio
async def test_resume_rejects_checkpoint_ledger_digest_that_disagrees_with_events():
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    runtime, handle, loop, _ = await setup_loop(model)
    running = await runtime.start_execution(
        run_id=handle.run_id,
        expected_revision=0,
        context=CONTEXT,
        idempotency_key="digest-start",
    )
    await runtime.pause_run(
        PauseRun(
            run_id=handle.run_id,
            expected_revision=running.revision,
            idempotency_key="digest-pause",
        ),
        CONTEXT,
    )
    command = await runtime.session_store.get_start_command(handle.run_id)
    state = AgentLoopCheckpointState(
        turn_id="turn_1",
        step_number=1,
        messages=await loop.context_assembler.initial_ledger(
            command, run_id=handle.run_id
        ),
    )
    suspended = await loop.commit_safe_point_suspension(
        await runtime.get_run(handle.run_id), state, CONTEXT
    )
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    await runtime.resume_run(
        ResumeRun(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            idempotency_key="digest-resume",
        ),
        CONTEXT,
    )
    payload = await getattr(runtime.session_store, 'export_state')()
    payload["checkpoints"][0]["state"]["ledger_digest"] = "sha256:tampered"
    restored_runtime = ephemeral_runtime()
    await getattr(restored_runtime.session_store, 'load_state')(payload)
    restored_loop = AgentLoopEngine(
        runtime=restored_runtime,
        model=cast(ModelProvider, ScriptedModelProvider(
            (ScriptedModelStep(events=(completed("should not run"),)),)
        )),
        tool_catalog=InMemoryToolCatalog(()),
        tool_executor=InMemoryToolExecutor({}, {}),
    )

    with pytest.raises(SageV2Error) as mismatch:
        await restored_loop.resume(handle.run_id, CONTEXT)
    assert mismatch.value.info.code == "loop.checkpoint_ledger_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "confirmed_state", [ReconcileState.SUCCEEDED, ReconcileState.FAILED]
)
@pytest.mark.parametrize("safe_to_resume", [True, False])
async def test_uncertain_tool_is_reconciled_without_duplicate_dispatch(
    confirmed_state, safe_to_resume
):
    definition = READ_TOOL.model_copy(update={"supports_reconciliation": True})
    executor = UncertainToolExecutor((confirmed_state,), safe_to_resume=safe_to_resume)
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("handled"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(definition,))
    loop.tool_executor = executor

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]

    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    assert len(executor.reconciliations) == 1
    assert types.index("tool.call.unknown") < types.index("tool.call.reconciling")
    assert types.index("tool.call.reconciling") < types.index("tool.call.reconciled")
    assert "tool.call.failed" not in types


@pytest.mark.asyncio
async def test_generic_write_failure_after_dispatch_is_unknown_not_failed():
    class ResponseLostExecutor:
        def __init__(self):
            self.remote_commits = 0

        async def execute(self, call, context):
            del call, context
            self.remote_commits += 1
            raise RuntimeError("response lost after remote commit")

    executor = ResponseLostExecutor()
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(tool_call("write_value"),)),)),)
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(WRITE_TOOL,))
    loop.tool_executor = executor
    loop.tool_policy = DefaultToolPolicy(
        approval_strategy=ApprovalStrategy.AUTO_APPROVE
    )

    suspended = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]

    assert suspended.state == RunState.SUSPENDED
    assert executor.remote_commits == 1
    assert "tool.call.unknown" in types
    assert "tool.call.failed" not in types


@pytest.mark.asyncio
async def test_authoritative_write_tool_error_is_failed_without_losing_content():
    class RejectedWriteExecutor:
        async def execute(self, call, context):
            del context
            return ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                content=(TextBlock(text="remote rejected the write: quota exceeded"),),
                error=RuntimeErrorInfo(
                    code="remote.write_rejected",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="write rejected",
                    safe_to_resume=True,
                    metadata={"tool_result_received": True},
                ),
                metadata={"tool_result_received": True},
            )

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(events=(completed("handled"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(WRITE_TOOL,))
    loop.tool_executor = RejectedWriteExecutor()
    loop.tool_policy = DefaultToolPolicy(
        approval_strategy=ApprovalStrategy.AUTO_APPROVE
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]
    tool_message = next(
        message for message in model.requests[1].messages if message.role == "tool"
    )

    assert result.state == RunState.COMPLETED
    assert "tool.call.failed" in types
    assert "tool.call.unknown" not in types
    assert cast(TextBlock, tool_message.content[0]).text == "remote rejected the write: quota exceeded"


@pytest.mark.asyncio
async def test_read_tool_generic_failure_remains_a_known_failure():
    class FailedReadExecutor:
        async def execute(self, call, context):
            del call, context
            raise RuntimeError("read provider unavailable")

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("handled"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(READ_TOOL,))
    loop.tool_executor = FailedReadExecutor()

    result = await loop.execute(handle.run_id, CONTEXT)
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]

    assert result.state == RunState.COMPLETED
    assert "tool.call.failed" in types
    assert "tool.call.unknown" not in types


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_read_tool_disappears_during_execution_and_run_continues(parallel):
    screenshot = READ_TOOL.model_copy(update={"name": "mcp_wishseen_screenshot_draft"})
    screenshot_call = tool_call(screenshot.name, {"key": "draft"})
    calls = (screenshot_call,)
    if parallel:
        calls += (tool_call().model_copy(update={"tool_call_id": "sibling"}),)
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done without a screenshot"),)),
        )
    )

    async def take_screenshot(call, context):
        loop.tool_catalog = InMemoryToolCatalog(())
        await loop.tool_catalog.get_tool(call.tool_name, run_id=call.owner_run_id)
        pytest.fail("the screenshot tool should be unavailable during execution")

    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(screenshot, READ_TOOL),
        handlers={screenshot.name: take_screenshot, READ_TOOL.name: tool_handler},
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)

    assert result.state == RunState.COMPLETED
    failed = [event for event in events if event.type == "tool.call.failed"]
    assert len(failed) == 1
    assert isinstance(failed[0].data, ToolEventData)
    assert failed[0].data.tool_call_id == screenshot_call.tool_call_id
    assert failed[0].data.error is not None
    assert failed[0].data.error.code == "tool.not_found"
    assert not any(event.type == "tool.call.unknown" for event in events)
    assert len(model.requests) == 2
    feedback = next(
        message
        for message in model.requests[1].messages
        if message.role == "tool" and message.tool_call_id == screenshot_call.tool_call_id
    )
    assert "tool.not_found" in cast(TextBlock, feedback.content[0]).text


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_reconciliation", [False, True])
async def test_unknown_write_outcome_is_settled_safely_when_tool_disappears(
    supports_reconciliation,
):
    class ResponseLostExecutor(UncertainToolExecutor):
        async def execute(self, call, context):
            self.calls.append(call)
            loop.tool_catalog = InMemoryToolCatalog(())
            raise ConnectionError("response lost after remote write")

    executor = ResponseLostExecutor((ReconcileState.SUCCEEDED,))
    definition = WRITE_TOOL.model_copy(
        update={"supports_reconciliation": supports_reconciliation}
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(definition.name),)),)),
            ScriptedModelStep(events=(completed("write verified"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        tools=(definition,),
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
    )
    loop.tool_executor = executor

    result = await loop.execute(handle.run_id, CONTEXT)
    types = [event.type for event in await runtime.session_store.read_events(handle.run_id)]

    assert len(executor.calls) == 1
    assert types.count("tool.call.unknown") == 1
    assert "tool.call.failed" not in types
    if supports_reconciliation:
        assert result.state == RunState.COMPLETED
        assert executor.reconciliations == [executor.calls[0].operation_id]
        assert types.index("tool.call.unknown") < types.index("tool.call.reconciled")
    else:
        assert result.state == RunState.SUSPENDED
        assert executor.reconciliations == []
        assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_pending_reconciliation_suspends_and_resume_reconciles_without_retry():
    definition = READ_TOOL.model_copy(update={"supports_reconciliation": True})
    executor = UncertainToolExecutor((ReconcileState.PENDING, ReconcileState.SUCCEEDED))
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("42"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(definition,))
    loop.tool_executor = executor

    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))
    checkpoint = await runtime.session_store.get_checkpoint(suspension.checkpoint_id)
    state = AgentLoopCheckpointCodec.decode(checkpoint.state)

    assert suspended.state == RunState.SUSPENDED
    assert state.pending_tool_phase == "reconciliation"
    assert interaction.allowed_decisions == (
        "reconcile",
        "confirm_succeeded",
        "mark_failed",
        "cancel",
    )
    await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision="reconcile",
            idempotency_key="reconcile_1",
        ),
        CONTEXT,
    )
    result = await loop.resume(handle.run_id, CONTEXT)

    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    assert len(executor.reconciliations) == 2


@pytest.mark.asyncio
async def test_non_reconcilable_unknown_requires_explicit_manual_resolution():
    executor = UncertainToolExecutor(())

    def assert_confirmed(request):
        assert request.messages[-1].role == "tool"
        assert request.messages[-1].content[0].text == "confirmed receipt 42"

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("42"),), assertion=assert_confirmed),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(READ_TOOL,))
    loop.tool_executor = executor
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    interaction = await runtime.session_store.get_interaction(cast(str, suspension.interaction_id))

    assert "reconcile" not in interaction.allowed_decisions
    await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision="confirm_succeeded",
            payload={"result_text": "confirmed receipt 42"},
            idempotency_key="confirm_1",
        ),
        CONTEXT,
    )
    result = await loop.resume(handle.run_id, CONTEXT)
    types = [
        event.type for event in await runtime.session_store.read_events(handle.run_id)
    ]

    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    assert executor.reconciliations == []
    assert types.count("tool.call.reconciled") == 1


# ---------- 审批记忆：approve_and_remember ----------


def _session_memory(runtime):
    return SessionApprovalMemory(runtime.session_store)


@pytest.mark.asyncio
@pytest.mark.parametrize("updated_policy", ["deny", "always", "changed-matcher"])
async def test_pending_approval_cannot_override_tightened_host_policy(updated_policy):
    from sagents.v2.agent.policy.tool_policy import ToolOperationAssessment, ToolPolicyAction
    from sagents.v2.agent.policy.plugins.tool_policy import exact_arguments_matcher

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_1"),)),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        tool_policy=DefaultToolPolicy(allow_persistent_approval=True),
        approval_memory=_session_memory,
    )
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension, interaction = await _pending_interaction(runtime, suspended)
    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id,
            suspended,
            suspension,
            interaction,
            "approve_and_remember",
            "remember_before_policy_change",
        ),
        CONTEXT,
    )
    if updated_policy == "deny":
        loop.tool_policy = DefaultToolPolicy(
            operation_assessor=lambda _: ToolOperationAssessment(
                action=ToolPolicyAction.DENY, reason="host now forbids this operation"
            ),
            operation_assessor_id="deny/v1",
        )
    elif updated_policy == "always":
        loop.tool_policy = DefaultToolPolicy(
            approval_strategy=ApprovalStrategy.ALWAYS_ASK
        )
    else:
        loop.tool_policy = DefaultToolPolicy(
            allow_persistent_approval=True,
            approval_matcher=lambda ctx: exact_arguments_matcher(ctx).model_copy(
                update={"fingerprint": "new-matcher"}
            ),
            approval_matcher_id="new/v1",
        )
    result = await loop.resume(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert len(executor.calls) == (0 if updated_policy == "deny" else 1)
    assert (
        await cast('ApprovalMemory', loop.approval_memory).list_remembered(session_id=result.session_id) == ()
    )
    events = await runtime.session_store.read_events(handle.run_id)
    assert "policy.approval.remembered" not in [event.type for event in events]
    if updated_policy == "deny":
        assert any(
            event.type == "policy.decision.recorded" and cast(InteractionEventData, event.data).decision == "deny"
            for event in events
        )


def _write_call(call_id: str, key: str = "a", value: str = "1") -> ModelToolCall:
    return ModelToolCall(
        tool_call_id=call_id, name="write_value", arguments={"key": key, "value": value}
    )


async def _pending_interaction(runtime, suspended):
    suspension = await runtime.session_store.get_suspension(suspended.suspension_id)
    interaction = await runtime.session_store.get_interaction(suspension.interaction_id)
    return suspension, interaction


def _approval_reply(
    run_id, suspended, suspension, interaction, decision, key, **payload
):
    return ReplyInteraction(
        run_id=run_id,
        suspension_id=suspension.suspension_id,
        interaction_id=interaction.interaction_id,
        expected_revision=suspended.revision,
        expected_suspension_revision=suspension.expected_revision,
        expected_interaction_revision=interaction.expected_revision,
        decision=decision,
        payload=payload,
        idempotency_key=key,
    )


@pytest.mark.asyncio
async def test_approve_and_remember_skips_approval_for_the_same_call_in_the_session():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_1"),)),)),
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_2"),)),)),
            ScriptedModelStep(
                events=(completed("", calls=(_write_call("call_3", key="b"),)),)
            ),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        tool_policy=DefaultToolPolicy(allow_persistent_approval=True),
        approval_memory=_session_memory,
    )
    memory = loop.approval_memory
    session_id = (await runtime.get_run(handle.run_id)).session_id

    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension, interaction = await _pending_interaction(runtime, suspended)
    assert interaction.allowed_decisions == (
        "approve_once",
        "approve_and_remember",
        "deny",
        "cancel",
    )
    assert interaction.payload["persistent_approval_allowed"] is True
    assert interaction.payload["approval_scopes"] == ["session"]
    assert interaction.payload["approval_matcher"]["tool_name"] == "write_value"

    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id,
            suspended,
            suspension,
            interaction,
            "approve_and_remember",
            "remember_1",
        ),
        CONTEXT,
    )
    again = await loop.resume(handle.run_id, CONTEXT)

    # call_2 参数完全相同 → 直接放行；call_3 参数不同 → 再次挂起。
    assert again.state == RunState.SUSPENDED
    assert [call.tool_call_id for call in executor.calls] == ["call_1", "call_2"]
    remembered = await cast('ApprovalMemory', memory).list_remembered(session_id=session_id)
    assert len(remembered) == 1
    assert remembered[0].scope == "session"
    assert remembered[0].remembered_by == "user_1"
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]
    assert types.count("tool.call.awaiting_approval") == 2
    assert types.count("policy.approval.remembered") == 1
    assert types.index("policy.approval.remembered") < types.index(
        "tool.call.dispatching"
    )
    audit = next(
        event for event in events if event.type == "policy.approval.remembered"
    )
    assert cast(PolicyEventData, audit.data).remembered_by == "user_1"
    assert cast(PolicyEventData, audit.data).remembered_scope == "session"
    assert cast(InteractionEventData, audit.data).decision == "approve_and_remember"
    auto_allowed = [
        event
        for event in events
        if event.type == "policy.decision.recorded"
        and cast(PolicyEventData, event.data).remembered_by == "user_1"
    ]
    assert len(auto_allowed) == 1
    assert cast(InteractionEventData, auto_allowed[0].data).decision == "allow"
    assert cast(PolicyEventData, auto_allowed[0].data).remembered_scope == "session"

    suspension, interaction = await _pending_interaction(runtime, again)
    assert (
        interaction.payload["approval_matcher"]["fingerprint"]
        != remembered[0].matcher.fingerprint
    )
    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id, again, suspension, interaction, "approve_once", "approve_3"
        ),
        CONTEXT,
    )
    final = await loop.resume(handle.run_id, CONTEXT)

    assert final.state == RunState.COMPLETED
    assert len(executor.calls) == 3
    # approve_once 不写记忆。
    assert len(await cast('ApprovalMemory', memory).list_remembered(session_id=session_id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_policy", "with_memory"),
    [
        pytest.param(None, True, id="default-policy-with-memory"),
        pytest.param(
            DefaultToolPolicy(allow_persistent_approval=True),
            False,
            id="persistent-policy-without-memory",
        ),
        pytest.param(
            DefaultToolPolicy(
                approval_strategy=ApprovalStrategy.ALWAYS_ASK,
                allow_persistent_approval=True,
            ),
            True,
            id="always-ask-with-memory",
        ),
    ],
)
async def test_remember_is_only_offered_when_policy_and_memory_both_allow(
    tool_policy, with_memory
):
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(_write_call("call_1"),)),)),)
    )
    runtime, handle, loop, _executor = await setup_loop(
        model,
        tool_policy=tool_policy,
        approval_memory=_session_memory if with_memory else None,
    )

    suspended = await loop.execute(handle.run_id, CONTEXT)
    _suspension, interaction = await _pending_interaction(runtime, suspended)

    assert interaction.allowed_decisions == ("approve_once", "deny", "cancel")
    assert "approval_scopes" not in interaction.payload


@pytest.mark.asyncio
async def test_remembered_approval_never_overrides_a_denial():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_1"),)),)),
            ScriptedModelStep(events=(completed("done"),)),
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_2"),)),)),
            ScriptedModelStep(events=(completed("denied anyway"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        tool_policy=DefaultToolPolicy(allow_persistent_approval=True),
        approval_memory=_session_memory,
    )
    session_id = (await runtime.get_run(handle.run_id)).session_id
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension, interaction = await _pending_interaction(runtime, suspended)
    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id,
            suspended,
            suspension,
            interaction,
            "approve_and_remember",
            "remember_1",
        ),
        CONTEXT,
    )
    assert (await loop.resume(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert len(await cast('ApprovalMemory', loop.approval_memory).list_remembered(session_id=session_id)) == 1

    # 同一 Session 里换一个没有 filesystem:write scope 的 actor：策略先 DENY，
    # 记忆只能收敛 REQUIRE_INTERACTION，绝不把 DENY 变成 ALLOW。
    unscoped = RequestContext(
        actor=ActorRef(
            principal_id="user_1",
            principal_type=PrincipalType.USER,
            tenant_id="tenant_1",
        )
    )
    second = await runtime.start_run(
        StartRun(
            session_id=session_id,
            agent_id="agent_test",
            input=(InputItem(role="user", content=(TextBlock(text="again"),)),),
            config=RunConfig(model_bindings={"primary": "test-model"}, max_steps=10),
            resolved_spec_hash="sha256:agent",
            idempotency_key="start_2",
        ),
        unscoped,
    )
    result = await loop.execute(second.run_id, unscoped)

    assert result.state == RunState.COMPLETED
    assert [call.tool_call_id for call in executor.calls] == ["call_1"]
    events = await runtime.session_store.read_events(second.run_id)
    decisions = [event for event in events if event.type == "policy.decision.recorded"]
    assert [cast(InteractionEventData, event.data).decision for event in decisions] == ["deny"]
    assert cast(PolicyEventData, decisions[0].data).remembered_by is None
    assert "tool.call.dispatching" not in [event.type for event in events]


@pytest.mark.asyncio
async def test_unsupported_scope_is_tightened_to_session():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_1"),)),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, _executor = await setup_loop(
        model,
        tool_policy=DefaultToolPolicy(allow_persistent_approval=True),
        approval_memory=_session_memory,
    )
    session_id = (await runtime.get_run(handle.run_id)).session_id
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension, interaction = await _pending_interaction(runtime, suspended)

    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id,
            suspended,
            suspension,
            interaction,
            "approve_and_remember",
            "remember_workspace",
            scope="workspace",
        ),
        CONTEXT,
    )
    assert (await loop.resume(handle.run_id, CONTEXT)).state == RunState.COMPLETED

    remembered = await cast('ApprovalMemory', loop.approval_memory).list_remembered(session_id=session_id)
    assert [value.scope for value in remembered] == ["session"]
    audit = next(
        event
        for event in await runtime.session_store.read_events(handle.run_id)
        if event.type == "policy.approval.remembered"
    )
    assert cast(PolicyEventData, audit.data).remembered_scope == "session"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["cancel", "mark_failed", "confirm_succeeded"])
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_manual_tool_resolution_survives_subsequent_approval(decision, language):
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("", calls=(_write_call("call_2"),)),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model, response_language=language
    )
    uncertain = UncertainToolExecutor(())
    loop.tool_executor = uncertain
    suspended = await loop.execute(handle.run_id, CONTEXT)
    suspension, interaction = await _pending_interaction(runtime, suspended)
    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id, suspended, suspension, interaction, decision, "resolve"
        ),
        CONTEXT,
    )
    loop.tool_executor = executor
    suspended = await loop.resume(handle.run_id, CONTEXT)
    assert suspended.state == RunState.SUSPENDED
    suspension, interaction = await _pending_interaction(runtime, suspended)
    await runtime.reply_interaction(
        _approval_reply(
            handle.run_id, suspended, suspension, interaction, "approve_once", "approve"
        ),
        CONTEXT,
    )
    result = await loop.resume(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert len(uncertain.calls) == 1
    assert [call.tool_call_id for call in executor.calls] == ["call_2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_decision", ["approve_once", "deny"])
@pytest.mark.parametrize("legacy_checkpoint", [False, True])
async def test_approval_restores_whole_tool_batch_before_next_model_request(
    first_decision,
    legacy_checkpoint,
):
    calls = (
        tool_call("write_value"),
        ModelToolCall(
            tool_call_id="call_2",
            name="write_value",
            arguments={"key": "b", "value": "2"},
        ),
        ModelToolCall(tool_call_id="call_3", name="read_value", arguments={"key": "b"}),
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model)
    run = await loop.execute(handle.run_id, CONTEXT)
    for index, decision in enumerate((first_decision, "approve_once")):
        assert run.state == RunState.SUSPENDED
        assert len(model.requests) == 1
        suspension, interaction = await _pending_interaction(runtime, run)
        if legacy_checkpoint:
            checkpoint = await runtime.session_store.get_checkpoint(cast(str, run.checkpoint_id))
            getattr(runtime.session_store, '_checkpoints')[checkpoint.checkpoint_id] = (
                checkpoint.model_copy(
                    update={
                        "state": {
                            key: value
                            for key, value in checkpoint.state.items()
                            if not key.startswith("pending_response_")
                            and key != "pending_questionnaire_completed"
                        }
                    }
                )
            )
        await runtime.reply_interaction(
            _approval_reply(
                run.run_id, run, suspension, interaction, decision, f"batch:{index}"
            ),
            CONTEXT,
        )
        # A new engine must recover the queue exclusively from the checkpoint
        # and canonical ledger, without any old loop-local response object.
        loop = AgentLoopEngine(
            runtime=runtime,
            model=cast(ModelProvider, model),
            tool_catalog=InMemoryToolCatalog((READ_TOOL, WRITE_TOOL)),
            tool_executor=executor,
        )
        run = await loop.resume(run.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert [call.tool_call_id for call in executor.calls] == (
        ["call_3", "call_1", "call_2"]
        if first_decision == "approve_once"
        else ["call_3", "call_2"]
    )
    request = model.requests[-1]
    assert [
        call.tool_call_id for message in request.messages for call in message.tool_calls
    ] == ["call_1", "call_2", "call_3"]
    assert [
        message.tool_call_id for message in request.messages if message.role == "tool"
    ] == ["call_3", "call_1", "call_2"]
    events = await runtime.session_store.read_events(run.run_id)
    assert len([event for event in events if event.type == "step.started"]) == 2
    assert len([event for event in events if event.type == "step.completed"]) == 2


@pytest.mark.asyncio
async def test_pause_during_tool_preserves_remaining_batch():
    started, finish = asyncio.Event(), asyncio.Event()

    async def blocking(call, context):
        if call.tool_call_id == "call_1":
            started.set()
            await finish.wait()
        return await tool_handler(call, context)

    calls = (
        tool_call(),
        ModelToolCall(tool_call_id="call_2", name="read_value", arguments={"key": "b"}),
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model, tools=(READ_TOOL,), handlers={"read_value": blocking}
    )
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(started.wait(), 1)
    run = await runtime.get_run(handle.run_id)
    await runtime.pause_run(
        PauseRun(
            run_id=run.run_id,
            expected_revision=run.revision,
            idempotency_key="pause-batch",
        ),
        CONTEXT,
    )
    finish.set()
    run = await asyncio.wait_for(task, 1)
    assert run.state == RunState.SUSPENDED
    suspension = await runtime.session_store.get_suspension(cast(str, run.suspension_id))
    await runtime.resume_run(
        ResumeRun(
            run_id=run.run_id,
            suspension_id=cast(str, run.suspension_id),
            expected_revision=run.revision,
            expected_suspension_revision=suspension.expected_revision,
            idempotency_key="resume-batch",
        ),
        CONTEXT,
    )
    run = await loop.resume(run.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert [call.tool_call_id for call in executor.calls] == ["call_1", "call_2"]
    assert [
        message.tool_call_id
        for message in model.requests[-1].messages
        if message.role == "tool"
    ] == ["call_2", "call_1"]


@pytest.mark.asyncio
async def test_worker_restart_restores_token_budget_before_continuing_model():
    started = asyncio.Event()

    async def interrupted(call, context) -> None:
        from sagents.v2.contracts.events import UsageEventData
        current = await runtime.get_run(call.owner_run_id)
        await runtime.session_store.commit_run(
            run_id=current.run_id, expected_revision=current.revision,
            expected_states={RunState.RUNNING}, new_state=RunState.RUNNING,
            context=context, idempotency_key="late-usage",
            drafts=(EventDraft(type="usage.recorded", data=UsageEventData(usage=UsageSummary(output_tokens=1))),),
        )
        started.set()
        await asyncio.Event().wait()

    runtime, handle, loop, _ = await setup_loop(
        ScriptedModelProvider(
            (
                ScriptedModelStep(
                    events=(
                        completed(
                            "",
                            calls=(tool_call(),),
                            input_tokens=900,
                            output_tokens=99,
                        ),
                    )
                ),
            )
        ),
        tools=(READ_TOOL,),
        handlers={"read_value": interrupted},
        max_total_tokens=1000,
    )
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    model = ScriptedModelProvider(())
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=InMemoryToolExecutor(
            {"read_value": READ_TOOL}, {"read_value": tool_handler}
        ),
    )
    run = await loop.recover_interrupted(handle.run_id, CONTEXT)
    checkpoint = await runtime.session_store.get_checkpoint(cast(str, cast('RunSnapshot', run).checkpoint_id))
    state = AgentLoopCheckpointCodec.decode(checkpoint.state)
    assert (state.total_input_tokens, state.total_output_tokens) == (900, 99)
    assert cast(RunSnapshot, run).state == RunState.FAILED
    assert cast(RuntimeErrorInfo, (await runtime.get_run_result(cast(RunSnapshot, run).run_id)).error).code == "budget.max_tokens"
    from sagents.v2.runtime.execution.budgets import run_tree_tokens
    assert await run_tree_tokens(runtime.session_store, cast('RunSnapshot', run)) == 1000
    assert model.requests == []


@pytest.mark.asyncio
async def test_worker_recovery_reconciles_each_started_parallel_call_without_replay():
    started = asyncio.Event()

    async def interrupted(call, context) -> None:
        started.set()
        await asyncio.Event().wait()

    calls = (
        tool_call(),
        ModelToolCall(tool_call_id="call_2", name="read_value", arguments={"key": "b"}),
    )
    runtime, handle, loop, _ = await setup_loop(
        ScriptedModelProvider(
            (ScriptedModelStep(events=(completed("", calls=calls),)),)
        ),
        tools=(READ_TOOL,),
        handlers={"read_value": interrupted},
    )
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    executor = InMemoryToolExecutor(
        {"read_value": READ_TOOL}, {"read_value": tool_handler}
    )
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=executor,
    )
    run = await loop.recover_interrupted(handle.run_id, CONTEXT)
    for index in range(2):
        assert cast(RunSnapshot, run).state == RunState.SUSPENDED
        assert model.requests == []
        suspension, interaction = await _pending_interaction(runtime, run)
        await runtime.reply_interaction(
            _approval_reply(
                cast(RunSnapshot, run).run_id,
                run,
                suspension,
                interaction,
                "confirm_succeeded",
                f"recover-batch:{index}",
            ),
            CONTEXT,
        )
        run = await loop.resume(cast(RunSnapshot, run).run_id, CONTEXT)
    assert cast(RunSnapshot, run).state == RunState.COMPLETED
    assert executor.calls == []
    assert [
        message.tool_call_id
        for message in model.requests[-1].messages
        if message.role == "tool"
    ] == ["call_1", "call_2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("questionnaire_first", [True, False])
async def test_questionnaire_completion_survives_batch_approval(questionnaire_first):
    questionnaire = ToolDefinition(
        name="questionnaire_async", description="Ask a question", input_schema={}
    )
    payload = {
        "success": True,
        "status": "awaiting_user_input",
        "validation_passed": True,
        "should_end": True,
        "questions": [{"id": "choice", "title": "Choose", "options": ["a", "b"]}],
    }

    async def ask(call, context):
        return ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=(JsonBlock(value=payload),),
        )

    calls = (
        ModelToolCall(
            tool_call_id="question", name="questionnaire_async", arguments={}
        ),
        tool_call("write_value"),
    )
    if not questionnaire_first:
        calls = tuple(reversed(calls))
    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=calls),)),)
    )
    judge = ScriptedModelProvider(())
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, judge)))
    runtime, handle, loop, executor = await setup_loop(
        model,
        tools=(questionnaire, WRITE_TOOL),
        handlers={"questionnaire_async": ask, "write_value": tool_handler},
        continuation_policy=policy,
    )
    run = await loop.execute(handle.run_id, CONTEXT)
    suspension, interaction = await _pending_interaction(runtime, run)
    await runtime.reply_interaction(
        _approval_reply(
            run.run_id, run, suspension, interaction, "approve_once", "question-batch"
        ),
        CONTEXT,
    )
    run = await loop.resume(run.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert len(executor.calls) == 2
    assert len(model.requests) == 1
    assert judge.requests == []
    events = await runtime.session_store.read_events(run.run_id)
    assert (
        next(
            cast(ContinuationEventData, event.data).reason_code
            for event in events
            if event.type == "continuation.decided"
        )
        == "tool.questionnaire_ready"
    )


@pytest.mark.asyncio
async def test_unavailable_tool_feedback_preserves_valid_siblings():
    missing = ModelToolCall(tool_call_id="missing", name="not_enabled", arguments={})
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(missing, tool_call())),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model, tools=(READ_TOOL,))
    run = await loop.execute(handle.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert len(executor.calls) == 1
    assert [
        m.tool_call_id for m in model.requests[-1].messages if m.role == "tool"
    ] == ["missing", "call_1"]


async def reply_pending_interaction(runtime, handle, snapshot, decision, key):
    """回答当前挂起的交互，返回该交互以便断言其 allowed_decisions。"""

    suspension = await runtime.session_store.get_suspension(snapshot.suspension_id)
    interaction = await runtime.session_store.get_interaction(suspension.interaction_id)
    await runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=snapshot.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision=decision,
            idempotency_key=key,
        ),
        CONTEXT,
    )
    return interaction


def persisted_tool_result(events, tool_call_id):
    """从 canonical Item 事件里取出某次工具调用落盘的结果 Item。"""

    for event in events:
        if event.type != "item.completed":
            continue
        item = event.data.item
        if (
            isinstance(item.data, ToolResultItemData)
            and item.data.tool_call_id == tool_call_id
        ):
            return item
    raise AssertionError(f"no persisted tool result for {tool_call_id}")


def two_write_steps_model():
    """两步都调用 write_value（各需一次审批），第三步收尾。"""

    return ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(
                events=(
                    completed(
                        "",
                        calls=(
                            ModelToolCall(
                                tool_call_id="call_2",
                                name="write_value",
                                arguments={"key": "b", "value": "2"},
                            ),
                        ),
                    ),
                )
            ),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["cancel", "mark_failed"])
async def test_manual_reconciliation_failure_keeps_the_checkpoint_ledger_resumable(
    decision,
):
    """人工核对以 cancel / mark_failed 结束后，下一次挂起再 resume 不能报 ledger 不一致。

    写进 checkpoint 的 ledger 摘要按内存 messages 计算，resume 时按 canonical Item
    事件重建；两者必须一致，所以内存里的工具结果消息必须来自真正落盘的 Item。
    """

    dispatches = []

    async def first_call_outcome_unknown(call, context):
        dispatches.append(call.tool_call_id)
        if len(dispatches) == 1:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="remote.rejected",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="remote rejected the write",
                    safe_to_resume=True,
                )
            )
        return await tool_handler(call, context)

    model = two_write_steps_model()
    runtime, handle, loop, _ = await setup_loop(
        model,
        handlers={
            "read_value": tool_handler,
            "write_value": first_call_outcome_unknown,
        },
    )

    awaiting_first = await loop.execute(handle.run_id, CONTEXT)
    await reply_pending_interaction(
        runtime, handle, awaiting_first, "approve_once", "approve_1"
    )
    unknown = await loop.resume(handle.run_id, CONTEXT)
    interaction = await reply_pending_interaction(
        runtime, handle, unknown, decision, "resolve_1"
    )
    awaiting_second = await loop.resume(handle.run_id, CONTEXT)

    assert unknown.state == RunState.SUSPENDED
    assert interaction.allowed_decisions == (
        "confirm_succeeded",
        "mark_failed",
        "cancel",
    )
    assert awaiting_second.state == RunState.SUSPENDED

    await reply_pending_interaction(
        runtime, handle, awaiting_second, "approve_once", "approve_2"
    )
    result = await loop.resume(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]
    persisted = persisted_tool_result(events, "call_1")
    tool_message = next(
        message
        for message in model.requests[1].messages
        if message.role == "tool" and message.tool_call_id == "call_1"
    )

    assert result.state == RunState.COMPLETED
    assert dispatches == ["call_1", "call_2"]
    assert types.count("tool.call.unknown") == 1
    assert (
        "tool.call.cancelled" if decision == "cancel" else "tool.call.reconciled"
    ) in types
    assert cast("Any", persisted).status == (
        ItemStatus.DECLINED if decision == "cancel" else ItemStatus.FAILED
    )
    assert cast(ToolResultItemData, cast("Any", persisted).data).error is not None
    assert cast(RuntimeErrorInfo, cast(ToolResultItemData, cast("Any", persisted).data).error).code == "tool.outcome_manually_failed"
    assert tool_message.content == cast(MessageItemData, cast("Any", persisted).data).content
    assert tool_message.metadata["manually_confirmed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("safe_to_resume", [True, False])
async def test_authoritative_tool_error_content_is_persisted_and_resumable(
    safe_to_resume,
):
    """带 tool_result_received 的失败：模型看到的内容与落盘 Item 一致，之后仍可 resume。"""

    class RejectedWriteExecutor:
        async def execute(self, call, context):
            del context
            return ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                content=(TextBlock(text="remote rejected the write: quota exceeded"),),
                error=RuntimeErrorInfo(
                    code="remote.write_rejected",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="write rejected",
                    safe_to_resume=safe_to_resume,
                    metadata={"tool_result_received": True},
                ),
                metadata={"tool_result_received": True},
            )

    model = two_write_steps_model()
    runtime, handle, loop, _ = await setup_loop(model, tools=(WRITE_TOOL,))
    loop.tool_executor = RejectedWriteExecutor()

    awaiting_first = await loop.execute(handle.run_id, CONTEXT)
    await reply_pending_interaction(
        runtime, handle, awaiting_first, "approve_once", "approve_1"
    )
    awaiting_second = await loop.resume(handle.run_id, CONTEXT)
    assert awaiting_second.state == RunState.SUSPENDED
    await reply_pending_interaction(
        runtime, handle, awaiting_second, "approve_once", "approve_2"
    )
    result = await loop.resume(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]
    persisted = persisted_tool_result(events, "call_1")
    tool_message = next(
        message
        for message in model.requests[1].messages
        if message.role == "tool" and message.tool_call_id == "call_1"
    )

    assert result.state == RunState.COMPLETED
    assert types.count("tool.call.failed") == 2
    assert "tool.call.unknown" not in types
    assert cast("Any", persisted).status == ItemStatus.FAILED
    assert cast(TextBlock, cast(MessageItemData, cast("Any", persisted).data).content[0]).text == "remote rejected the write: quota exceeded"
    assert cast(ToolResultItemData, cast("Any", persisted).data).error is not None
    assert cast(RuntimeErrorInfo, cast(ToolResultItemData, cast("Any", persisted).data).error).message_key == "error.provider_permanent"
    assert tool_message.content == cast(MessageItemData, cast("Any", persisted).data).content


@pytest.mark.asyncio
async def test_write_failure_marked_not_applied_is_a_known_failure():
    """写工具的错误若带 side_effect_state=not_applied，就是普通失败，不进人工核对。"""

    async def denied_before_write(call, context):
        del call, context
        raise SageV2Error(
            RuntimeErrorInfo(
                code="sandbox.permission_denied",
                category=ErrorCategory.POLICY_DENIED,
                message="path is outside the workspace",
                safe_to_resume=True,
                metadata={"side_effect_state": "not_applied"},
            )
        )

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(events=(completed("handled"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model, handlers={"read_value": tool_handler, "write_value": denied_before_write}
    )
    loop.tool_policy = DefaultToolPolicy(
        approval_strategy=ApprovalStrategy.AUTO_APPROVE
    )

    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    types = [event.type for event in events]
    failed = next(event for event in events if event.type == "tool.call.failed")

    assert result.state == RunState.COMPLETED
    assert "tool.call.unknown" not in types
    assert "interaction.requested" not in types
    assert cast(RuntimeErrorInfo, cast(RunEventData, failed.data).error).code == "sandbox.permission_denied"
    assert cast(RuntimeErrorInfo, cast(RunEventData, failed.data).error).metadata["side_effect_state"] == "not_applied"


@pytest.mark.asyncio
async def test_cancel_during_a_cooperative_tool_releases_run_resources():
    """Run 在工具执行中被取消：循环不会回到安全点，dispatch 必须自己释放 Run 级工具资源。"""

    started = asyncio.Event()
    tool = ToolDefinition(
        name="cooperative_wait",
        description="wait cooperatively",
        input_schema={"type": "object"},
        side_effect_level=SideEffectLevel.READ,
        cancel_semantics=CancelSemantics.COOPERATIVE,
    )
    call = ModelToolCall(tool_call_id="call_cooperative", name=tool.name, arguments={})

    async def handler(tool_call, _context):
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=(call,)),)),)
    )
    runtime, handle, loop, executor = await setup_loop(
        model, tools=(tool,), handlers={tool.name: handler}
    )
    released = []
    original_release = executor.release_run

    async def release_run(run_id):
        released.append(run_id)
        await original_release(run_id)

    executor.release_run = release_run
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(started.wait(), timeout=1)
    current = await runtime.get_run(handle.run_id)
    await runtime.cancel_run(
        CancelRun(
            run_id=handle.run_id,
            expected_revision=current.revision,
            idempotency_key="cancel-cooperative-tool",
        ),
        CONTEXT,
    )

    result = await asyncio.wait_for(execution, timeout=1)

    assert result.state == RunState.CANCELLED
    assert released == [handle.run_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("max_steps", [1, 3])
async def test_output_limit_preserves_partial_answer_and_bounded_continuation(
    max_steps,
):
    partial = completed("First, verify the input. Next,")
    partial = partial.model_copy(
        update={
            "response": cast('ModelResponse', partial.response).model_copy(update={"finish_reason": "length"})
        }
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(partial,)),
            ScriptedModelStep(events=(completed("validate the result and finish."),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, tools=(), max_steps=max_steps)
    result = await loop.execute(handle.run_id, CONTEXT)
    if max_steps == 1:
        assert result.state == RunState.SUSPENDED
        assert len(model.requests) == 1
    else:
        assert result.state == RunState.COMPLETED
        assert len(model.requests) == 2
        text = "\n".join(
            getattr(block, "text", "")
            for message in model.requests[1].messages
            for block in message.content
        )
        assert "First, verify the input. Next," in text
        assert "without repeating earlier text" in text
    events = await runtime.session_store.read_events(handle.run_id)
    assert sum(event.type == "run.completed" for event in events) == (max_steps > 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve_once", "deny"])
async def test_image_followup_survives_approval_and_engine_restart(decision, tmp_path):
    from sagents.v2.runtime.artifact import FilesystemArtifactStore
    from sagents.v2.runtime.artifact.images import snapshot_image

    store = FilesystemArtifactStore(tmp_path / "artifacts")
    uri = await snapshot_image(store, b"snapshot-image")

    async def image_handler(call, context):
        result = await tool_handler(call, context)
        return result.model_copy(
            update={
                "metadata": {
                    "followup_user_message": {
                        "content": [
                            {"kind": "text", "text": "Inspect frame"},
                            {"kind": "image", "uri": uri, "mime_type": "image/jpeg"},
                        ],
                        "metadata": {
                            "tool_source": "analyze_image",
                            "tool_context": True,
                            "image_path": "/workspace/frame.png",
                        },
                    }
                }
            }
        )

    calls = (
        tool_call("read_value"),
        ModelToolCall(
            tool_call_id="call_2",
            name="write_value",
            arguments={"key": "b", "value": "2"},
        ),
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        handlers={
            "read_value": image_handler,
            "write_value": tool_handler,
        },
    )
    setattr(loop.context_assembler, 'artifact_store', store)
    run = await loop.execute(handle.run_id, CONTEXT)
    assert run.state == RunState.SUSPENDED
    suspension, interaction = await _pending_interaction(runtime, run)
    await runtime.reply_interaction(
        _approval_reply(
            run.run_id, run, suspension, interaction, decision, "image:approval"
        ),
        CONTEXT,
    )
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL, WRITE_TOOL)),
        tool_executor=executor,
        context_assembler=DefaultContextAssembler(
            history_reader=runtime.session_store,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        ),
    )
    run = await loop.resume(run.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    messages = tuple(m for m in model.requests[-1].messages if m.role != "system")
    assert [m.role for m in messages] == ["user", "assistant", "tool", "tool", "user"]
    assert [m.tool_call_id for m in messages if m.role == "tool"] == [
        "call_1",
        "call_2",
    ]
    assert cast(ImageBlock, messages[-1].content[-1]).uri.startswith("data:image/jpeg;base64,")
    assert len([call for call in executor.calls if call.tool_call_id == "call_1"]) == 1

    command = await runtime.session_store.get_start_command(run.run_id)
    replay = await loop.ledger_rebuilder.rebuild(
        command,
        run_id=run.run_id,
        through_run_sequence=run.last_run_sequence,
    )
    batch = next(index for index, message in enumerate(replay) if message.tool_calls)
    assert [message.role for message in replay[batch : batch + 4]] == [
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert cast(ImageBlock, replay[batch + 3].content[-1]).uri == uri
    assert all(
        not str(getattr(block, "uri", "")).startswith("data:")
        for block in replay[batch + 3].content
    )


@pytest.mark.asyncio
async def test_reported_usage_does_not_estimate_next_tool_step():
    first = completed("", calls=(tool_call(),))
    first = first.model_copy(
        update={
            "response": cast('ModelResponse', first.response).model_copy(
                update={
                    "usage": UsageSummary(
                        reported=True,
                        input_tokens=2000,
                        cached_input_tokens=1500,
                        output_tokens=100,
                    ),
                }
            )
        }
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(first,)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    before, after = model.requests
    budget = after.metadata["request_budget"]
    assert budget["accounting_method"] == "provider_reported"
    assert "estimated_input_tokens" not in budget
    assert after.messages[: len(before.messages)] == before.messages


@pytest.mark.asyncio
# Error transport and locale selection are independent. Cover every failure
# shape, plus localized diagnostics and structured content on the real loop.
@pytest.mark.parametrize("language,failure", [
    ("en", "missing"), ("en", "permission"), ("en", "validation"),
    ("en", "empty"), ("en", "structured"), ("zh", "missing"), ("pt", "structured"),
])
async def test_tool_failure_details_reach_model_and_durable_history(language, failure):
    from sagents.v2.context.session_history import SessionEventModelProjector
    from sagents.v2.i18n import localize_error

    path = "/workspace/motion-studio/assets/index.json"
    detail = f"File not found: {path}"
    structured = (
        JsonBlock(value={"path": path, "reason": "missing"}),
        TextBlock(text="Check the workspace-relative path."),
    )

    class FailedExecutor:
        async def execute(self, call, context):
            if failure == "missing":
                raise FileNotFoundError(path)
            if failure == "permission":
                raise PermissionError(f"Read denied: {path}")
            error = RuntimeErrorInfo(
                code="tool.arguments_invalid",
                category=ErrorCategory.VALIDATION,
                message=detail,
                safe_to_resume=True,
                metadata={"side_effect_state": "not_applied"},
            )
            if failure == "validation":
                raise SageV2Error(error)
            return ToolExecutionResult(
                tool_call_id=call.tool_call_id,
                operation_id=call.operation_id,
                error=localize_error(error, language),
                content=structured if failure == "structured" else (),
            )

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("handled"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model, response_language=language)
    loop.tool_executor = FailedExecutor()
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    persisted = persisted_tool_result(events, "call_1")
    live = next(
        message for message in model.requests[1].messages if message.role == "tool"
    )
    replay = next(
        message
        for message in SessionEventModelProjector().project(events)
        if message.role == "tool"
    )
    assert result.state == RunState.COMPLETED
    assert live.content == cast(MessageItemData, cast("Any", persisted).data).content == replay.content
    assert path not in cast(RuntimeErrorInfo, cast(ToolResultItemData, cast("Any", persisted).data).error).message
    if failure == "structured":
        assert live.content == structured
    else:
        assert path in cast(TextBlock, live.content[0]).text
        if failure in {"missing", "permission"}:
            assert (
                "FileNotFoundError" if failure == "missing" else "PermissionError"
            ) in cast(TextBlock, live.content[0]).text

    if failure == "missing":
        for legacy_content in [(), (TextBlock(text=cast(RuntimeErrorInfo, cast(ToolResultItemData, cast("Any", persisted).data).error).message),)]:
            legacy_events = tuple(
                event.model_copy(
                    update={
                        "data": event.data.model_copy(
                            update={
                                "item": event.data.item.model_copy(
                                    update={
                                        "data": event.data.item.data.model_copy(
                                            update={"content": legacy_content}
                                        )
                                    }
                                )
                            }
                        )
                    }
                )
                if isinstance(event.data, ItemEventData)
                and event.data.item is not None
                and event.data.item.item_id == cast("Any", persisted).item_id
                else event
                for event in events
            )
            restored = next(
                message
                for message in SessionEventModelProjector().project(legacy_events)
                if message.role == "tool"
            )
            assert path in cast(TextBlock, restored.content[0]).text
            assert "FileNotFoundError" in cast(TextBlock, restored.content[0]).text


@pytest.mark.asyncio
async def test_output_self_check_numeric_repair_reaches_author_and_completes():
    from unittest.mock import AsyncMock
    from app.v2.desktop.backend.openui import OpenUiParser
    from app.v2.desktop.backend.openui_completion import OpenUiOutputChecker
    from sagents.v2.agent.policy.output_self_check import OutputSelfCheckPolicy

    bad = '```openui\nroot = Stack([NumberInput("cups", "Cups", 100, 0, 1000, 1), Computed("Unit cost", "divide", [1000, "cups"])])\n```'
    good = bad.replace("100, 0, 1000, 1", "100, 1, 1000, 1")

    def assert_feedback(request):
        text = request.messages[-1].content[0].text
        assert "[output.self_check]" in text
        assert "When cups=0" in text
        assert "complete replacement OpenUI block" in text

    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed(bad),)),
            ScriptedModelStep(assertion=assert_feedback, events=(completed(good),)),
        )
    )
    delegate = AsyncMock()
    delegate.decide.return_value = ContinuationDecision(
        action=ContinuationAction.COMPLETE_RUN, reason_code="done", reason="done"
    )
    parser = OpenUiParser()
    try:
        runtime, handle, loop, executor = await setup_loop(
            model,
            continuation_policy=OutputSelfCheckPolicy(
                delegate,
                OpenUiOutputChecker(parser),
            ),
        )
        result = await loop.execute(handle.run_id, CONTEXT)
        assert result.state == RunState.COMPLETED
        assert not executor.calls
        assert len(model.requests) == 2
    finally:
        await parser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["tool_selection", "memory_recall", "request_preparation"]
)
@pytest.mark.parametrize("typed", [True, False])
async def test_pre_model_failure_releases_session_and_only_recall_degrades(phase, typed, monkeypatch):
    # Retry scheduling/cancellation has its own timing tests. Keep every retry
    # here, but avoid real provider backoff in a recovery-questionnaire test.
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)
    failure = RuntimeErrorInfo(
        code="model.provider_transient",
        category=ErrorCategory.PROVIDER_TRANSIENT,
        message="model endpoint unreachable",
        retryable=True,
        safe_to_resume=True,
    )
    should_fail = True

    def fail():
        if should_fail:
            raise SageV2Error(failure) if typed else ConnectionError(failure.message)

    class Selection(RecentToolSelectionPolicy):
        async def prepare(self, context):
            if phase == "tool_selection":
                fail()
            await super().prepare(context)

    class Recall:
        async def generate(self, user_input, *, run_id):
            fail()
            return "hello"

    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("hello"),)),))
    runtime, handle, loop, executor = await setup_loop(
        model,
        tool_selection_policy=Selection(),
        automatic_memory_recall=phase == "memory_recall",
        memory_recall_query_generator=Recall(),
    )
    original_prepare = loop.step_request_builder.prepare

    async def prepare(**kwargs):
        fail()
        return await original_prepare(**kwargs)

    if phase == "request_preparation":
        loop.step_request_builder.prepare = prepare
    result = await loop.execute(handle.run_id, CONTEXT)
    if phase == "memory_recall":
        # The query provider is optional. This catalog has no search_memory,
        # so the fallback must leave the primary request unblocked.
        assert result.state == RunState.COMPLETED
        assert len(model.requests) == 1
        assert not executor.calls
        assert (await runtime.session_store.get_session(handle.session_id)).active_serial_run_id is None
        return
    assert result.state == RunState.FAILED
    events = await runtime.session_store.read_events(handle.run_id)
    assert events[-1].type == "run.failed"
    assert not any(event.type == "interaction.requested" for event in events)
    assert model.requests == []
    assert executor.calls == []
    error = cast(RunEventData, events[-1].data).error
    assert error.code == (
        failure.code if typed else "loop.request_preparation_failed"
        if phase == "request_preparation" else "loop.preparation_failed"
    )
    assert error.metadata["recovery_questionnaire"]["resumable"] is False
    assert (await runtime.session_store.get_session(handle.session_id)).active_serial_run_id is None


@pytest.mark.asyncio
async def test_nonresumable_request_preparation_failure_emits_terminal_questionnaire():
    runtime, handle, loop, _ = await setup_loop(ScriptedModelProvider(()))

    async def prepare(**kwargs):
        raise SageV2Error(
            RuntimeErrorInfo(
                code="context.summarizer.source_too_large",
                category=ErrorCategory.VALIDATION,
                message="summary source exceeds budget",
                safe_to_resume=False,
            )
        )

    loop.step_request_builder.prepare = prepare
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    assert result.state == RunState.FAILED
    assert events[-1].type == "run.failed"
    assert (
        cast(RuntimeErrorInfo, cast(RunEventData, events[-1].data).error).metadata["recovery_questionnaire"]["resumable"] is False
    )
    assert cast(RuntimeErrorInfo, cast(RunEventData, events[-1].data).error).metadata["recovery_questionnaire"]["questions"]


def argument_error(*, truncated=True, usage=None):
    from sagents.v2.model.plugins._shared.wire import parse_tool_arguments

    try:
        parse_tool_arguments(
            '{"value":"unfinished',
            tool_call_id="partial",
            name="write_value",
            diagnostic_context={
                "finish_reason": "length" if truncated else "tool_calls",
                "usage": usage or {},
            },
        )
    except SageV2Error as exc:
        return exc.info
    raise AssertionError("expected invalid arguments")


@pytest.mark.asyncio
@pytest.mark.parametrize("truncated", [True, False])
async def test_model_argument_repair_preserves_prior_tools_and_accounts_failed_usage(
    truncated, monkeypatch,
):
    from tests.sagents.v2.test_checkpoint_retention import capture_completion_checkpoints

    checkpoints = capture_completion_checkpoints(monkeypatch)
    executions = []

    async def write(call, context):
        executions.append(call.arguments["value"])
        return await tool_handler(call, context)

    error = argument_error(
        truncated=truncated, usage={"input_tokens": 20, "output_tokens": 50}
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(completed("", calls=(tool_call("write_value"),)),)
            ),
            ScriptedModelStep(events=(), error=error),
            ScriptedModelStep(
                events=(
                    completed(
                        "",
                        calls=(
                            ModelToolCall(
                                tool_call_id="repaired",
                                name="write_value",
                                arguments={"key": "b", "value": "2"},
                            ),
                        ),
                    ),
                )
            ),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(
        model,
        handlers={"write_value": write},
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert executions == ["1", "2"]
    request = model.requests[2]
    guidance = "\n".join(
        getattr(b, "text", "") for m in request.messages for b in m.content
    )
    assert "Do not continue its partial JSON" in guidance
    assert "incremental edits" in guidance
    assert not any(
        call.tool_call_id == "partial"
        for m in request.messages
        for call in m.tool_calls
    )
    assert any(m.role == "tool" for m in request.messages)
    events = await runtime.session_store.read_events(handle.run_id)
    assert sum(e.type == "step.retry_scheduled" for e in events) == 1
    assert (
        sum(cast(UsageEventData, e.data).usage.output_tokens for e in events if e.type == "usage.recorded")
        == 56
    )
    assert not any(e.type == "interaction.requested" for e in events)
    assert result.checkpoint_id is None
    checkpoint = checkpoints[handle.run_id]
    assert checkpoint.state["model_argument_recovery_attempts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_steps", "max_total_tokens", "expected_calls"),
    [(10, None, 3), (1, None, 1), (10, 10, 1)],
)
async def test_model_argument_repair_is_bounded_by_attempts_steps_and_tokens(
    max_steps, max_total_tokens, expected_calls
):
    error = argument_error(usage={"input_tokens": 10, "output_tokens": 10})
    model = ScriptedModelProvider(
        tuple(ScriptedModelStep(events=(), error=error) for _ in range(5))
    )
    runtime, handle, loop, _ = await setup_loop(
        model, max_steps=max_steps, max_total_tokens=max_total_tokens
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    assert len(model.requests) == expected_calls
    events = await runtime.session_store.read_events(handle.run_id)
    assert not any(e.type == "tool.call.started" for e in events)
    assert (
        sum(cast(UsageEventData, e.data).usage.output_tokens for e in events if e.type == "usage.recorded")
        == expected_calls * 10
    )
    checkpoint = await runtime.session_store.get_checkpoint(cast(str, result.checkpoint_id))
    assert checkpoint.state["total_output_tokens"] == (expected_calls - 1) * 10


@pytest.mark.asyncio
async def test_argument_recovery_budget_survives_pause_and_new_engine():
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(), error=argument_error()),
            ScriptedModelStep(events=(completed("not emitted"),), delay_yields=100000),
        )
    )
    runtime, handle, loop, executor = await setup_loop(model)
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    while len(model.requests) < 2 and not task.done():
        await asyncio.sleep(0)
    current = await runtime.get_run(handle.run_id)
    await runtime.pause_run(
        PauseRun(
            run_id=handle.run_id,
            expected_revision=current.revision,
            idempotency_key="pause-argument-recovery",
        ),
        CONTEXT,
    )
    suspended = await asyncio.wait_for(task, timeout=5)
    assert suspended.state == RunState.SUSPENDED
    checkpoint = await runtime.session_store.get_checkpoint(cast(str, suspended.checkpoint_id))
    assert checkpoint.state["model_argument_recovery_attempts"] == 1
    suspension = await runtime.session_store.get_suspension(cast(str, suspended.suspension_id))
    await runtime.resume_run(
        ResumeRun(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            idempotency_key="resume-argument-recovery",
        ),
        CONTEXT,
    )
    fresh_model = ScriptedModelProvider(
        tuple(ScriptedModelStep(events=(), error=argument_error()) for _ in range(4))
    )
    fresh = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, fresh_model),
        tool_catalog=loop.tool_catalog,
        tool_executor=executor,
    )
    result = await fresh.resume(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    # The request sent before pause remains charged; only one repair remains.
    assert len(fresh_model.requests) == 1
    final_checkpoint = await runtime.session_store.get_checkpoint(cast(str, result.checkpoint_id))
    assert final_checkpoint.state["model_argument_recovery_attempts"] == 1
    assert final_checkpoint.state["model_recovery"]["counts"]["arguments"] == 2


@pytest.mark.asyncio
async def test_unsafe_model_error_with_similar_code_is_not_automatically_retried():
    error = argument_error().model_copy(
        update={
            "category": ErrorCategory.UNCERTAIN_SIDE_EFFECT,
            "metadata": {"side_effect_state": "unknown"},
        }
    )
    model = ScriptedModelProvider((ScriptedModelStep(events=(), error=error),))
    runtime, handle, loop, _ = await setup_loop(model)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    assert len(model.requests) == 1
    assert not any(
        e.type == "step.retry_scheduled"
        for e in await runtime.session_store.read_events(handle.run_id)
    )


@pytest.mark.asyncio
async def test_repaired_step_discards_partial_stream_items_from_model_history(monkeypatch):
    from tests.sagents.v2.test_checkpoint_retention import capture_completion_checkpoints

    checkpoints = capture_completion_checkpoints(monkeypatch)

    class PartialErrorModel(ScriptedModelProvider):
        async def _stream(self, request):
            step = await self._claim_step(request)
            for event in step.events:
                yield event
            if step.error:
                raise SageV2Error(step.error)

    model = PartialErrorModel(
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(
                        kind=ModelEventKind.TEXT_DELTA, delta="unfinished preview"
                    ),
                    ModelStreamEvent(
                        kind=ModelEventKind.REASONING_DELTA, delta="abandoned reasoning"
                    ),
                ),
                error=argument_error(),
            ),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    events = await runtime.session_store.read_events(handle.run_id)
    abandoned = [
        cast(ItemEventData, e.data).item
        for e in events
        if e.type == "item.completed" and cast(ItemSnapshot, cast(ItemEventData, e.data).item).status == ItemStatus.CANCELLED
    ]
    assert len(abandoned) == 2
    prompt = "\n".join(
        getattr(b, "text", "") for m in model.requests[1].messages for b in m.content
    )
    assert "unfinished preview" not in prompt
    assert "abandoned reasoning" not in prompt
    assert result.checkpoint_id is None
    checkpoint = checkpoints[handle.run_id]
    command = await runtime.session_store.get_start_command(handle.run_id)
    ledger = await loop.ledger_rebuilder.rebuild(
        command, run_id=handle.run_id, through_run_sequence=checkpoint.run_sequence
    )
    assert digest_ledger(ledger) == checkpoint.state["ledger_digest"]


async def _wait_for_tool_event(runtime, run_id, event_type, call_id):
    async def wait():
        while True:
            events = await runtime.session_store.read_events(run_id)
            if any(
                event.type == event_type and event.data.tool_call_id == call_id
                for event in events
            ):
                return events
            await asyncio.sleep(0)

    return await asyncio.wait_for(wait(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["read_value", "write_value"])
async def test_parallel_tools_overlap_and_publish_fast_result_before_slow_siblings(
    tool_name, monkeypatch,
):
    entered = set()
    all_entered = asyncio.Event()
    release = {f"call_{index}": asyncio.Event() for index in range(3)}

    async def handler(call, context):
        entered.add(call.tool_call_id)
        if len(entered) == 3:
            all_entered.set()
        await release[call.tool_call_id].wait()
        return await tool_handler(call, context)

    calls = tuple(
        tool_call(tool_name).model_copy(update={"tool_call_id": call_id})
        for call_id in release
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        handlers={"read_value": handler, "write_value": handler},
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
    )
    commit = runtime.session_store.commit_run
    start_batches = []

    async def record_starts(**kwargs):
        result = await commit(**kwargs)
        starts = tuple(
            event.data.tool_call_id for event in result.events
            if event.type == "tool.call.started" and isinstance(event.data, ToolEventData)
        )
        if starts:
            start_batches.append(starts)
        return result

    monkeypatch.setattr(runtime.session_store, "commit_run", record_starts)
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    try:
        # A sequential executor cannot reach this barrier: no handler may finish yet.
        await asyncio.wait_for(all_entered.wait(), 2)
        assert start_batches == [tuple(release)]
        assert len(model.requests) == 1
        release["call_1"].set()
        events = await _wait_for_tool_event(
            runtime, handle.run_id, "tool.call.succeeded", "call_1"
        )
        assert sum(event.type == "tool.call.started" for event in events) == 3
        assert sum(event.type == "tool.call.succeeded" for event in events) == 1
        assert not task.done()
        assert len(model.requests) == 1
        for gate in release.values():
            gate.set()
        run = await asyncio.wait_for(task, 2)
        assert run.state == RunState.COMPLETED
        assert len(executor.calls) == 3
        assert len({call.operation_id for call in executor.calls}) == 3
        assert {
            message.tool_call_id
            for message in model.requests[-1].messages
            if message.role == "tool"
        } == set(release)
    finally:
        for gate in release.values():
            gate.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_parallel_uncertain_results_resume_without_replaying_successful_sibling():
    entered = set()
    all_entered = asyncio.Event()

    async def handler(call, context):
        entered.add(call.tool_call_id)
        if len(entered) == 3:
            all_entered.set()
        await all_entered.wait()
        if call.tool_call_id != "call_ok":
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="tool.response_lost",
                    category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                    message="response lost",
                    safe_to_resume=True,
                )
            )
        return await tool_handler(call, context)

    calls = tuple(
        tool_call("write_value").model_copy(update={"tool_call_id": call_id})
        for call_id in ("call_unknown_1", "call_ok", "call_unknown_2")
    )
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    policy = DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE)
    runtime, handle, loop, executor = await setup_loop(
        model,
        handlers={"write_value": handler},
        tool_policy=policy,
    )
    run = await asyncio.wait_for(loop.execute(handle.run_id, CONTEXT), 2)
    for index in range(2):
        assert run.state == RunState.SUSPENDED
        assert len(model.requests) == 1
        assert len(executor.calls) == 3
        suspension, interaction = await _pending_interaction(runtime, run)
        await runtime.reply_interaction(
            _approval_reply(
                run.run_id,
                run,
                suspension,
                interaction,
                "confirm_succeeded",
                f"unknown:{index}",
            ),
            CONTEXT,
        )
        loop = AgentLoopEngine(
            runtime=runtime,
            model=cast(ModelProvider, model),
            tool_catalog=InMemoryToolCatalog((WRITE_TOOL,)),
            tool_executor=executor,
            tool_policy=policy,
        )
        run = await loop.resume(run.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert len(executor.calls) == 3
    events = await runtime.session_store.read_events(run.run_id)
    assert sum(event.type == "tool.call.succeeded" for event in events) == 1
    assert sum(event.type == "tool.call.reconciled" for event in events) == 2


@pytest.mark.asyncio
async def test_parallel_restart_consumes_saved_error_receipt_without_execution():
    blocked = asyncio.Event()

    async def handler(call, context):
        if call.tool_call_id == "call_1":
            blocked.set()
            await asyncio.Event().wait()
        await blocked.wait()
        raise ValueError("read failed")

    calls = (tool_call(), tool_call().model_copy(update={"tool_call_id": "call_2"}))
    runtime, handle, loop, executor = await setup_loop(
        ScriptedModelProvider(
            (ScriptedModelStep(events=(completed("", calls=calls),)),)
        ),
        tools=(READ_TOOL,),
        handlers={"read_value": handler},
    )
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    try:
        await _wait_for_tool_event(
            runtime, handle.run_id, "tool.call.received", "call_2"
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=executor,
    )
    run = await loop.recover_interrupted(handle.run_id, CONTEXT)
    assert cast(RunSnapshot, run).state == RunState.SUSPENDED
    suspension, interaction = await _pending_interaction(runtime, run)
    checkpoint = await runtime.session_store.get_checkpoint(cast(str, cast('RunSnapshot', run).checkpoint_id))
    assert (
        cast('ToolCall', AgentLoopCheckpointCodec.decode(checkpoint.state).pending_tool_call).tool_call_id
        == "call_1"
    )
    await runtime.reply_interaction(
        _approval_reply(
            cast(RunSnapshot, run).run_id,
            run,
            suspension,
            interaction,
            "confirm_succeeded",
            "receipt-restart",
        ),
        CONTEXT,
    )
    run = await loop.resume(cast(RunSnapshot, run).run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert len(executor.calls) == 2
    events = await runtime.session_store.read_events(run.run_id)
    failures = [event for event in events if event.type == "tool.call.failed"]
    assert len(failures) == 1
    assert cast(ToolEventData, failures[0].data).tool_call_id == "call_2"


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_first", [False, True])
async def test_parallel_parent_cancellation_drains_every_tool(pause_first):
    active = set()
    both_started = asyncio.Event()

    async def handler(call, context):
        active.add(call.tool_call_id)
        if len(active) == 2:
            both_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(call.tool_call_id)

    calls = (tool_call(), tool_call().model_copy(update={"tool_call_id": "call_2"}))
    runtime, handle, loop, _ = await setup_loop(
        ScriptedModelProvider(
            (ScriptedModelStep(events=(completed("", calls=calls),)),)
        ),
        tools=(READ_TOOL,),
        handlers={"read_value": handler},
    )
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    try:
        await asyncio.wait_for(both_started.wait(), 1)
        if pause_first:
            run = await runtime.get_run(handle.run_id)
            await runtime.pause_run(
                PauseRun(
                    run_id=run.run_id,
                    expected_revision=run.revision,
                    idempotency_key="pause-parallel-cancel",
                ),
                CONTEXT,
            )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not active
        events = await runtime.session_store.read_events(handle.run_id)
        assert {
            cast(ToolEventData, event.data).tool_call_id
            for event in events
            if event.type == "tool.call.unknown"
        } == {"call_1", "call_2"}
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_parallel_tool_context_survives_later_uncertain_sibling():
    async def handler(call, context):
        if call.tool_call_id == "call_2":
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="tool.response_lost",
                    category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                    message="response lost",
                    safe_to_resume=True,
                )
            )
        result = await tool_handler(call, context)
        return result.model_copy(
            update={
                "metadata": {
                    "followup_user_message": {
                        "content": [
                            {"kind": "text", "text": "Supplemental tool context"}
                        ],
                        "metadata": {
                            "tool_context": True,
                            "source_tool_call_id": call.tool_call_id,
                        },
                    }
                }
            }
        )

    calls = (tool_call(), tool_call().model_copy(update={"tool_call_id": "call_2"}))
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=calls),)),
            ScriptedModelStep(events=(completed("done"),)),
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model,
        tools=(READ_TOOL,),
        handlers={"read_value": handler},
    )
    run = await loop.execute(handle.run_id, CONTEXT)
    assert run.state == RunState.SUSPENDED
    suspension, interaction = await _pending_interaction(runtime, run)
    await runtime.reply_interaction(
        _approval_reply(
            run.run_id,
            run,
            suspension,
            interaction,
            "confirm_succeeded",
            "context-unknown",
        ),
        CONTEXT,
    )
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL,)),
        tool_executor=executor,
    )
    run = await loop.resume(run.run_id, CONTEXT)
    assert run.state == RunState.COMPLETED
    assert len(executor.calls) == 2
    followups = [
        message
        for message in model.requests[-1].messages
        if message.metadata.get("tool_context")
    ]
    assert len(followups) == 1
    assert cast(TextBlock, followups[0].content[0]).text == "Supplemental tool context"


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("tool_name", ["read_value", "write_value"])
async def test_transient_model_retries_preserve_completed_tool_work(
    monkeypatch, recover, tool_name
):
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)
    error = RuntimeErrorInfo(
        code="model.provider_transient",
        category=ErrorCategory.PROVIDER_TRANSIENT,
        message="upstream unavailable",
        retryable=True,
        safe_to_resume=True,
    )
    steps = [ScriptedModelStep(events=(completed(calls=(tool_call(tool_name),)),))]
    steps.extend([ScriptedModelStep(events=(), error=error)] * (3 if recover else 4))
    if recover:
        steps.append(ScriptedModelStep(events=(completed("done"),)))
    model = ScriptedModelProvider(tuple(steps))
    runtime, handle, loop, _ = await setup_loop(
        model,
        transient_retry_limit=3,
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    assert result.state == (RunState.COMPLETED if recover else RunState.FAILED)
    assert len([e for e in events if e.type == "step.retry_scheduled"]) == 3
    assert len([e for e in events if e.type == "tool.call.started"]) == 1
    assert all(req.messages == model.requests[1].messages for req in model.requests[2:])


@pytest.mark.asyncio
async def test_transient_model_failure_cancels_partial_output_before_retry(monkeypatch):
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)

    class PartialFailureModel(ScriptedModelProvider):
        async def _stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 2:
                yield completed("done")
                return
            yield ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="partial")
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="model.provider_transient",
                    category=ErrorCategory.PROVIDER_TRANSIENT,
                    message="upstream unavailable",
                    retryable=True,
                    safe_to_resume=True,
                )
            )

    model = PartialFailureModel(())
    runtime, handle, loop, _ = await setup_loop(model)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert len(model.requests) == 2
    events = await runtime.session_store.read_events(handle.run_id)
    assert len([e for e in events if e.type == "step.retry_scheduled"]) == 1
    partial = [
        cast(ItemEventData, e.data).item
        for e in events
        if e.type == "item.completed" and cast(ItemSnapshot, cast(ItemEventData, e.data).item).status.value == "cancelled"
    ]
    assert len(partial) == 1
    assert all("partial" not in str(m.content) for m in model.requests[1].messages)


@pytest.mark.asyncio
async def test_cancel_during_provider_backoff_stops_without_another_request(
    monkeypatch,
):
    model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(),
                error=RuntimeErrorInfo(
                    code="model.provider_transient",
                    category=ErrorCategory.PROVIDER_TRANSIENT,
                    message="upstream unavailable",
                    retryable=True,
                    safe_to_resume=True,
                ),
            ),
        )
    )
    runtime, handle, loop, _ = await setup_loop(model)
    monkeypatch.setattr(loop, "_PROVIDER_RETRY_BASE_SECONDS", 30)
    waiting = asyncio.Event()
    original = loop._wait_for_model_retry

    async def wait(run_id, delay, *, transient):
        waiting.set()
        return await original(run_id, delay, transient=transient)

    monkeypatch.setattr(loop, "_wait_for_model_retry", wait)
    execution = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(waiting.wait(), 1)
    current = await runtime.get_run(handle.run_id)
    await runtime.cancel_run(
        CancelRun(
            run_id=handle.run_id,
            expected_revision=current.revision,
            idempotency_key="cancel-provider-backoff",
        ),
        CONTEXT,
    )
    result = await asyncio.wait_for(execution, 1)
    assert result.state == RunState.CANCELLED
    assert len(model.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream_code", ["context_length_exceeded", "server_error"])
@pytest.mark.parametrize("recover", [False, True])
async def test_responses_stream_failure_recovers_through_real_adapter_and_loop(
    monkeypatch, upstream_code, recover
):
    from types import SimpleNamespace
    from sagents.v2.context import (
        InMemoryConversationSummaryStore,
        PersistentSummaryContextReducer,
    )
    from sagents.v2.context.session_history import SessionHistoryLedgerBuilder
    from sagents.v2.model import OpenAIResponsesConfig, OpenAIResponsesModelProvider

    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)
    summary_requests = []

    class Summary:
        async def summarize(self, request):
            summary_requests.append(request)
            return "Earlier work verified; continue the current request."

    class HistoryAssembler(DefaultContextAssembler):
        async def initial_ledger(self, command, *, run_id=None):
            return (
                ModelMessage(
                    role="user", content=(TextBlock(text="old history " * 1_500),)
                ),
                ModelMessage(role="assistant", content=(TextBlock(text="old answer"),)),
                ModelMessage(
                    role="user", content=(TextBlock(text="current exact request"),)
                ),
            )

    class Stream:
        def __init__(self, events):
            self.events = events
            self.closed = False

        def __aiter__(self):
            return self.iterate()

        async def iterate(self):
            for event in self.events:
                yield event

        async def close(self):
            self.closed = True

    class Responses:
        def __init__(self):
            self.calls = []
            self.streams = []

        async def create(self, **payload):
            self.calls.append(payload)
            events = (
                (
                    {
                        "type": "error",
                        "code": upstream_code,
                        "message": "upstream rejected request",
                    },
                )
                if len(self.calls) == 1 or not recover
                else (
                    {"type": "response.output_text.delta", "delta": "done"},
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "response_done",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [
                                        {"type": "output_text", "text": "done"}
                                    ],
                                }
                            ],
                        },
                    },
                )
            )
            stream = Stream(events)
            self.streams.append(stream)
            return stream

    responses = Responses()
    model = OpenAIResponsesModelProvider(
        OpenAIResponsesConfig(
            model="fake-primary",
            capabilities=ModelCapabilities(
                supports_streaming=True,
                supports_tools=True,
                supports_parallel_tool_calls=True,
                supports_reasoning=True,
                supports_multimodal_input=True,
                supports_structured_output=True,
            ),
        ),
        client=SimpleNamespace(responses=responses),
    )
    reducer = PersistentSummaryContextReducer(
        InMemoryConversationSummaryStore(),
        summarizer=Summary(),
        summary_target_tokens=192,
    )
    assembler = HistoryAssembler(
        budget=ContextBudget(max_input_tokens=16_000, reserve_output_tokens=2_048),
        reducer=reducer,
    )
    runtime, handle, loop, _ = await setup_loop(
        model, tools=(), context_assembler=assembler
    )
    assembler.history = SessionHistoryLedgerBuilder(runtime.session_store)
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == (RunState.COMPLETED if recover else RunState.FAILED)
    context_error = upstream_code == "context_length_exceeded"
    assert len(responses.calls) == (
        (2 if recover else 3) if context_error else (2 if recover else 4)
    )
    assert all(stream.closed for stream in responses.streams)
    events = await runtime.session_store.read_events(handle.run_id)
    retries = [e for e in events if e.type == "step.retry_scheduled"]
    assert len(retries) == (
        (1 if recover else 3) if context_error else (1 if recover else 3)
    )
    assert not any(e.type == "interaction.requested" for e in events)
    if context_error:
        assert summary_requests
        assert "<conversation_summary>" in str(responses.calls[1]["input"])
        assert "current exact request" in str(responses.calls[1]["input"])
        assert "old history " * 100 not in str(responses.calls[1]["input"])
        assert cast(RuntimeErrorInfo, cast(RunEventData, retries[0].data).error).code == "model.context_window_exceeded"
    else:
        assert not summary_requests
        assert responses.calls[0]["input"] == responses.calls[1]["input"]
        assert cast(RuntimeErrorInfo, cast(RunEventData, retries[0].data).error).code == "model.provider_transient"


@pytest.mark.asyncio
async def test_context_recovery_stops_after_six_retries_without_executing_tools():
    from sagents.v2.context import (
        InMemoryConversationSummaryStore,
        PersistentSummaryContextReducer,
    )

    overflow = RuntimeErrorInfo(
        code="model.context_window_exceeded",
        category=ErrorCategory.VALIDATION,
        message="API context rejected",
        safe_to_resume=True,
    )
    model = ScriptedModelProvider(
        tuple(ScriptedModelStep(events=(), error=overflow) for _ in range(20))
    )

    class Summary:
        async def summarize(self, request):
            return "earlier facts"

    class History(DefaultContextAssembler):
        async def initial_ledger(self, command, *, run_id=None):
            return (
                *(
                    ModelMessage(
                        role="assistant", content=(TextBlock(text=f"fact {i} " * 1000),)
                    )
                    for i in range(100)
                ),
                *(await super().initial_ledger(command, run_id=run_id)),
            )

    assembler = History(
        reducer=PersistentSummaryContextReducer(
            InMemoryConversationSummaryStore(),
            summarizer=Summary(),
            # Leave enough history to exercise the six-retry limit rather than
            # exhausting compression progress with the default recent window.
            protected_recent_units=100,
        )
    )
    runtime, handle, loop, executor = await setup_loop(
        model, context_assembler=assembler
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    assert len(model.requests) == 7
    events = await runtime.session_store.read_events(handle.run_id)
    assert len([e for e in events if e.type == "step.retry_scheduled"]) == 6
    assert [cast(StepEventData, e.data).attempt for e in events if e.type == "step.retry_scheduled"] == list(range(1, 7))
    assert not any(e.type == "tool.call.started" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_restart", [False, True])
async def test_mcp_unknown_returns_error_and_keeps_parallel_results(cold_restart):
    from contextlib import asynccontextmanager
    from sagents.v2.tool import McpServerConfig, McpToolPlugin

    context = CONTEXT.model_copy(
        update={
            "actor": CONTEXT.actor.model_copy(
                update={"scopes": ("tool.external_side_effect",)}
            )
        }
    )
    dispatches = []

    class Session:
        async def list_tools(self):
            return {
                "tools": [
                    {
                        "name": "read_value",
                        "description": "Remote operation",
                        "inputSchema": {"type": "object"},
                    }
                ]
            }

        async def call_tool(self, name, arguments):
            dispatches.append(arguments["value"])
            if arguments["value"] == "unknown":
                raise ExceptionGroup(
                    "transport group", [ConnectionError("response lost")]
                )
            return {"content": [{"type": "text", "text": "saved sibling receipt"}]}

    @asynccontextmanager
    async def factory(config):
        yield Session()

    bridge = McpToolPlugin(
        (McpServerConfig(name="sample", protocol="stdio", command="fake"),),
        session_factory=factory,
    )
    definitions = await bridge.list_tools(run_id="discovery")
    calls = tuple(
        ModelToolCall(
            tool_call_id=f"call_{n}",
            name=definitions[0].name,
            arguments={"value": value},
        )
        for n, value in enumerate(("unknown", "saved"), 1)
    )
    def interrupt_before_inference(request):
        if cold_restart:
            raise asyncio.CancelledError

    model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("", calls=calls),)),
         ScriptedModelStep(events=(completed("done"),), assertion=interrupt_before_inference))
    )
    runtime, handle, loop, _ = await setup_loop(
        model, tools=definitions, actor_context=context
    )
    loop.tool_executor = bridge
    if cold_restart:
        with pytest.raises(asyncio.CancelledError):
            await loop.execute(handle.run_id, context)
        cold = ephemeral_runtime()
        await getattr(cold.session_store, 'load_state')(await getattr(runtime.session_store, 'export_state')())
        runtime = cold
        model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))

        class NeverExecute:
            async def execute(self, call, context):
                raise AssertionError("committed sibling/error must not be replayed")

        loop = AgentLoopEngine(runtime=runtime, model=cast(ModelProvider, model),
                               tool_catalog=InMemoryToolCatalog(definitions), tool_executor=cast('ToolExecutor', NeverExecute()))
        result = await loop.recover_interrupted(handle.run_id, context)
    else:
        result = await loop.execute(handle.run_id, context)
    assert cast('RunSnapshot', result).state == RunState.COMPLETED
    events = await runtime.session_store.read_events(handle.run_id)
    assert not any(e.type == "run.failed" for e in events)
    assert (
        cast(TextBlock, cast(MessageItemData, cast("Any", persisted_tool_result(events, "call_2")).data).content[0]).text
        == "saved sibling receipt"
    )

    assert sorted(dispatches) == ["saved", "unknown"]
    messages = [m for m in model.requests[-1].messages if m.role == "tool"]
    assert sorted(cast(str, m.tool_call_id) for m in messages) == ["call_1", "call_2"]
    by_id = {m.tool_call_id: m for m in messages}
    assert cast(TextBlock, by_id["call_2"].content[0]).text == "saved sibling receipt"
    assert "check_status_before_retry" in cast(TextBlock, by_id["call_1"].content[0]).text
    assert "ConnectionError: response lost" in cast(TextBlock, by_id["call_1"].content[0]).text
    events = await runtime.session_store.read_events(handle.run_id)
    assert sum(e.type == "tool.call.started" for e in events) == 2
    assert sum(e.type == "tool.call.failed" for e in events) == 1
    assert not any(e.type == "interaction.requested" for e in events)
    assert not any(e.type == "run.failed" for e in events)


@pytest.mark.asyncio
async def test_default_outage_recovery_is_finite_without_replaying_write(monkeypatch):
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)
    error = RuntimeErrorInfo(
        code="model.provider_transient", category=ErrorCategory.PROVIDER_TRANSIENT,
        message="network unavailable", retryable=True,
    )
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed(calls=(tool_call("write_value"),)),)),
        *([ScriptedModelStep(events=(), error=error)] * 30),
        ScriptedModelStep(events=(completed("done"),)),
    ))
    runtime, handle, loop, executor = await setup_loop(
        model, max_steps=3, transient_retry_limit=cast('int', None),
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    assert len(executor.calls) == 1
    events = await runtime.session_store.read_events(handle.run_id)
    retries = [e for e in events if e.type == "step.retry_scheduled"]
    assert len(retries) == 2
    assert all(cast(RuntimeErrorInfo, cast(RunEventData, e.data).error).metadata["automatic_recovery"] for e in retries)
    assert not [e for e in events if e.type == "interaction.requested"]
    assert all(req.messages == model.requests[1].messages for req in model.requests[2:])


@pytest.mark.asyncio
async def test_network_failure_in_request_preparation_recovers_automatically(monkeypatch):
    monkeypatch.setattr(AgentLoopEngine, "_PROVIDER_RETRY_BASE_SECONDS", 0)
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    runtime, handle, loop, _ = await setup_loop(model, transient_retry_limit=cast('int', None))
    original = loop.step_request_builder.prepare
    attempts = 0

    async def prepare(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise SageV2Error(RuntimeErrorInfo(
                code="context.provider_unavailable", category=ErrorCategory.PROVIDER_TRANSIENT,
                message="auxiliary model offline", retryable=True,
            ))
        return await original(**kwargs)

    monkeypatch.setattr(loop.step_request_builder, "prepare", prepare)
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert attempts == 3
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_network_retry_checkpoint_recovers_after_worker_restart(monkeypatch):
    error = RuntimeErrorInfo(
        code="model.provider_transient", category=ErrorCategory.PROVIDER_TRANSIENT,
        message="network unavailable", retryable=True,
    )
    model = ScriptedModelProvider((ScriptedModelStep(events=(), error=error),))
    runtime, handle, loop, _ = await setup_loop(model)
    waiting = asyncio.Event()

    async def wait(run_id, delay, *, transient):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "_wait_for_model_retry", wait)
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    await asyncio.wait_for(waiting.wait(), 2)
    checkpoint = await runtime.session_store.get_latest_checkpoint(handle.run_id)
    state = AgentLoopCheckpointCodec.decode(checkpoint.state)
    assert state.provider_retry_attempts == 1
    assert state.provider_retry_at is not None
    assert state.retry_model_step
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    recovered_model = ScriptedModelProvider((ScriptedModelStep(events=(completed("recovered"),)),))
    recovered = AgentLoopEngine(
        runtime=runtime, model=cast(ModelProvider, recovered_model),
        tool_catalog=InMemoryToolCatalog((READ_TOOL, WRITE_TOOL)),
        tool_executor=InMemoryToolExecutor(
            {"read_value": READ_TOOL, "write_value": WRITE_TOOL},
            {"read_value": tool_handler, "write_value": tool_handler},
        ),
    )
    delays = []

    async def record_wait(run_id, delay, *, transient):
        delays.append(delay)

    monkeypatch.setattr(recovered, "_wait_for_model_retry", record_wait)
    result = await recovered.recover_interrupted(handle.run_id, CONTEXT)
    assert cast('RunSnapshot', result).state == RunState.COMPLETED
    assert len(delays) == 1 and delays[0] > 0
    assert len(recovered_model.requests) == 1


@pytest.mark.asyncio
async def test_network_retry_respects_deadline_without_another_provider_request():
    model = ScriptedModelProvider((ScriptedModelStep(events=(), error=RuntimeErrorInfo(
        code="model.provider_transient", category=ErrorCategory.PROVIDER_TRANSIENT,
        message="offline", retryable=True,
    )),))
    runtime, handle, loop, _ = await setup_loop(
        model, deadline_seconds=0.05, transient_retry_limit=cast('int', None),
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.FAILED
    assert len(model.requests) == 1
    assert cast(RuntimeErrorInfo, (await runtime.get_run_result(result.run_id)).error).metadata["recovery"]["reason"] == "retry_after_exceeds_deadline"
    assert not any(event.type == "interaction.requested" for event in await runtime.session_store.read_events(result.run_id))


@pytest.mark.asyncio
async def test_network_retry_wait_honors_user_cancel():
    model = ScriptedModelProvider((ScriptedModelStep(events=(), error=RuntimeErrorInfo(
        code="model.provider_transient", category=ErrorCategory.PROVIDER_TRANSIENT,
        message="offline", retryable=True,
    )),))
    runtime, handle, loop, _ = await setup_loop(model, transient_retry_limit=cast('int', None))
    task = asyncio.create_task(loop.execute(handle.run_id, CONTEXT))
    for _ in range(100):
        events = await runtime.session_store.read_events(handle.run_id)
        if any(e.type == "step.retry_scheduled" for e in events):
            break
        await asyncio.sleep(0.005)
    current = await runtime.get_run(handle.run_id)
    await runtime.cancel_run(CancelRun(
        run_id=handle.run_id, expected_revision=current.revision,
        idempotency_key="cancel-outage-recovery",
    ), CONTEXT)
    assert (await asyncio.wait_for(task, 2)).state == RunState.CANCELLED
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_lost_sandbox_stops_run_before_next_model_request():
    async def lost_before_write(call, context):
        from sagents.v2.tool.official.runtime import sandbox_denials_not_applied
        with sandbox_denials_not_applied():
            raise SageV2Error(RuntimeErrorInfo(
                code="sandbox.lost", category=ErrorCategory.RESOURCE_LOST,
                message="sandbox resource monitor failed; host recovery required",
                metadata={"side_effect_state": "not_applied"},
            ))

    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed("", calls=(tool_call("write_value"),)),)),
        ScriptedModelStep(events=(completed("must not be requested"),)),
    ))
    runtime, handle, loop, _ = await setup_loop(
        model, handlers={"read_value": tool_handler, "write_value": lost_before_write}
    )
    loop.tool_policy = DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE)
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    assert result.state == RunState.FAILED
    assert len(model.requests) == 1
    assert not any(e.type == "tool.call.unknown" for e in events)
    failure = cast(RunEventData, next(e for e in events if e.type == "tool.call.failed").data).error
    assert cast('RuntimeErrorInfo', failure).category == ErrorCategory.RESOURCE_LOST
    assert not cast('RuntimeErrorInfo', failure).safe_to_resume
    assert cast('RuntimeErrorInfo', failure).metadata["side_effect_state"] == "not_applied"


@pytest.mark.asyncio
@pytest.mark.parametrize("settled", [False, True])
async def test_partial_sandbox_failure_reports_details_and_agent_continues(settled):
    async def interrupted(call, context) -> None:
        raise SageV2Error(RuntimeErrorInfo(
            code="sandbox.lost", category=ErrorCategory.RESOURCE_LOST,
            message="memory_bytes=134217728 exceeds memory_limit_bytes=67108864; inspect partial files",
            safe_to_resume=True,
            metadata=({"process_settled": True, "side_effect_state": "may_have_applied",
                       "do_not_replay": True} if settled else {"side_effect_state": "not_applied"}),
        ))
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed("", calls=(tool_call("write_value"),)),)),
        ScriptedModelStep(events=(completed("continuing with available tools"),)),
    ))
    runtime, handle, loop, _ = await setup_loop(
        model, handlers={"read_value": tool_handler, "write_value": interrupted}
    )
    loop.tool_policy = DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE)
    result = await loop.execute(handle.run_id, CONTEXT)
    events = await runtime.session_store.read_events(handle.run_id)
    assert result.state == RunState.COMPLETED
    assert len(model.requests) == 2
    assert not any(e.type in {"tool.call.unknown", "interaction.requested"} for e in events)
    tool_message = next(m for m in model.requests[1].messages if m.role == "tool")
    assert "134217728" in str(tool_message.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["auto", "required", "none"])
async def test_model_cannot_execute_catalog_tool_outside_request(choice):
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed("", calls=(tool_call("write_value"),)),)),
        ScriptedModelStep(events=(completed("handled"),)),
    ))
    runtime, handle, loop, executor = await setup_loop(model, tools=(READ_TOOL, WRITE_TOOL))
    original = loop.step_request_builder.prepare

    async def restricted(**kwargs):
        from dataclasses import replace

        step = await original(**kwargs)
        tools = tuple(tool for tool in step.request.tools if tool.name == READ_TOOL.name)
        if choice == "none":
            tools = step.request.tools
        return replace(step, request=step.request.model_copy(update={"tools": tools, "tool_choice": choice}))

    loop.step_request_builder.prepare = restricted
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert not executor.calls
    events = await runtime.session_store.read_events(handle.run_id)
    assert not any(event.type == "tool.call.dispatching" for event in events)
    failure, = [event for event in events if event.type == "tool.call.failed"]
    assert failure.data.error.code == "tool.not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["events", "large", "inline", "tampered"])
async def test_pre_judge_checkpoint_repairs_invalid_json_after_worker_upgrade(monkeypatch, history):
    from sagents.v2.agent import engine

    class PartialModel(ScriptedModelProvider):
        async def stream(self, request):
            if len(self.requests) == 1:
                self.requests.append(request)
                yield ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="discard this draft")
                raise SageV2Error(argument_error(truncated=False))
            async for event in super().stream(request):
                yield event

    writes = []

    async def write(call, context):
        writes.append(call.arguments["value"])
        result = await tool_handler(call, context)
        if history == "large":
            result.metadata["padding"] = "x" * (257 * 1024)
        return result

    policy = DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE)
    first = tool_call("write_value")
    repaired = ModelToolCall(tool_call_id="fixed", name="write_value", arguments={"key": "b", "value": "2"})
    model = PartialModel((
        ScriptedModelStep(events=(completed("", calls=(first,)),)),
        ScriptedModelStep(events=(completed("", calls=(repaired,)),)),
        ScriptedModelStep(events=(completed("done"),)),
    ))
    runtime, handle, loop, executor = await setup_loop(model, handlers={"write_value": write}, tool_policy=policy)
    original = AgentLoopEngine._tool_result_message

    def old_result(result):
        message = original(result)
        message.metadata.pop("runtime_tool_status")
        if history == "tampered":
            return message.model_copy(update={"content": (TextBlock(text="different result"),)})
        return message

    with monkeypatch.context() as patch:
        patch.setattr(AgentLoopEngine, "_tool_result_message", staticmethod(old_result))
        patch.setattr(engine, "can_defer_run", lambda *a, **kw: len(model.requests) == 2)
        if history in {"large", "inline"}:
            encode = loop.persistence.history.encode

            async def encode_with_base(sid, state, context, **kwargs):
                return await encode(sid, state.model_copy(update={"storage_history_base": ()}), context, **kwargs)

            patch.setattr(loop.persistence.history, "encode", encode_with_base)
        run = await loop.execute(handle.run_id, CONTEXT)
    assert run.state == RunState.RUNNING
    checkpoint = await runtime.session_store.get_checkpoint(run.checkpoint_id)
    assert ("recovery_run_prefix" in checkpoint.state) == (history == "inline")
    events = await runtime.session_store.read_events(handle.run_id)
    assert any(e.type == "item.completed" and e.data.item.status == "cancelled" for e in events)
    assert events[-2].type == "step.retry_scheduled"
    fresh = AgentLoopEngine(runtime=runtime, model=model, tool_catalog=loop.tool_catalog,
                            tool_executor=executor, tool_policy=policy)
    if history == "tampered":
        with pytest.raises(SageV2Error) as mismatch:
            await fresh.recover_interrupted(handle.run_id, CONTEXT)
        assert mismatch.value.info.code == "loop.checkpoint_ledger_mismatch"
        assert writes == ["1"]
        assert len(model.requests) == 2
        return
    recovered = await fresh.recover_interrupted(handle.run_id, CONTEXT)
    assert recovered.state == RunState.COMPLETED
    assert writes == ["1", "2"]
    messages = model.requests[2].messages
    assert [m.metadata.get("runtime_tool_status") for m in messages if m.role == "tool"] == ["completed"]
    assert "discard this draft" not in str(messages)
    assert "Do not continue its partial JSON" in str(messages)
