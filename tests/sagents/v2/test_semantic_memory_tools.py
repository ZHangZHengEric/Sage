from types import SimpleNamespace
from sagents.v2.memory.plugins.semantic.admission import SemanticMemoryAdmission
import pytest

from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from sagents.v2.memory.plugins.semantic.tools import semantic_tool_provider
from sagents.v2.memory.plugins.semantic.service import SemanticMemoryService
from sagents.v2.testing.runtime import ephemeral_runtime
from sagents.v2.tool import ToolCall
from tests.sagents.v2.test_managed_memory_sqlite import store as store


CONTEXT = RequestContext(actor=ActorRef(principal_id="user", tenant_id="tenant", principal_type=PrincipalType.USER))


async def call(provider, name, args, run, key):
    return await provider.executor.execute(ToolCall(tool_name=name, tool_call_id=key, operation_id=key,
        idempotency_key=key, owner_run_id=run.run_id, owner_session_id=run.session_id, owner_agent_id="agent", arguments=args), CONTEXT)


@pytest.mark.parametrize("recall,write,expected", [(False,False,set()), (True,False,{"search_memory","get_memory"}),
    (False,True,{"remember_memory","revise_memory","forget_memory"}), (True,True,{"search_memory","get_memory","remember_memory","revise_memory","forget_memory"})])
async def test_plugin_tool_permissions_are_enforced(store, recall, write, expected):
    service = SemanticMemoryService(store, engine=SemanticMemoryEngine(store), recall_enabled=recall, auto_write=write)
    provider = semantic_tool_provider(SimpleNamespace(memory_service=service))
    assert {t.name for t in await provider.catalog.list_tools(run_id="run")} == expected


async def test_real_tool_execution_across_sessions_and_snapshot_publication(store):
    runtime = ephemeral_runtime()
    service = SemanticMemoryService(store, engine=SemanticMemoryEngine(store), session_store=runtime.session_store)
    provider = semantic_tool_provider(SimpleNamespace(memory_service=service))
    first = await runtime.start_run(StartRun(agent_id="agent", input=(), resolved_spec_hash="spec", idempotency_key="first"), CONTEXT)
    result = await call(provider, "remember_memory", {"content":"持续使用中文", "kind":"preference"}, first, "remember")
    memory_id = result.content[0].value["memory_ids"][0]
    second = await runtime.start_run(StartRun(agent_id="agent", input=(), resolved_spec_hash="spec", idempotency_key="second"), CONTEXT)
    read = await call(provider, "get_memory", {"memory_id":memory_id}, second, "get")
    visible = read.content[0].value["memory"]
    assert visible["content"] == "持续使用中文"
    assert "scope" not in visible
    assert set(visible["sources"][0]) == {"session_id","run_id","publication_id"}
    snapshot = await runtime.start_run(StartRun(agent_id="agent", input=(), resolved_spec_hash="spec", idempotency_key="snapshot",
                                                session_concurrency_mode="snapshot_isolated"), CONTEXT)
    staged = await call(provider, "remember_memory", {"content":"尚未发布"}, snapshot, "pending")
    assert staged.content[0].value["status"] == "pending_publication"
    assert await service.engine.get(await service.scope_for_run(snapshot.run_id, CONTEXT), staged.content[0].value["memory_ids"][0]) is None


async def test_restart_reconciliation_uses_durable_receipt_and_does_not_reexecute(store):
    runtime = ephemeral_runtime()
    service = SemanticMemoryService(store, engine=SemanticMemoryEngine(store), session_store=runtime.session_store)
    first = await runtime.start_run(StartRun(agent_id="agent",input=(),resolved_spec_hash="spec",idempotency_key="first"),CONTEXT)
    original = ToolCall(tool_name="remember_memory",tool_call_id="call",operation_id="operation",idempotency_key="intent",
                        owner_run_id=first.run_id,owner_session_id=first.session_id,arguments={"content":"持久记忆"})
    provider = semantic_tool_provider(SimpleNamespace(memory_service=service))
    result = await provider.executor.execute(original,CONTEXT)
    restored_store = type(store)(store.root)
    restarted = semantic_tool_provider(SimpleNamespace(memory_service=SemanticMemoryService(restored_store,
        engine=SemanticMemoryEngine(restored_store),session_store=runtime.session_store)))
    verified = await restarted.executor.reconcile_call(original,CONTEXT)
    assert verified.state.value == "succeeded"
    assert verified.result == result
    absent = original.model_copy(update={"operation_id":"missing","idempotency_key":"missing"})
    missing = await restarted.executor.reconcile_call(absent,CONTEXT)
    assert missing.state.value == "failed"
    assert missing.error.metadata["side_effect_state"] == "not_applied"
    scope = await service.scope_for_run(first.run_id,CONTEXT)
    assert len(await store.profile_records(scope,limit=10)) == 1


async def test_plugin_search_projection_deduplication_and_tool_cleanup(store):
    runtime = ephemeral_runtime()
    service = SemanticMemoryService(store, engine=SemanticMemoryEngine(store), session_store=runtime.session_store)
    provider = semantic_tool_provider(SimpleNamespace(memory_service=service))
    run = await runtime.start_run(StartRun(agent_id="agent", input=(), resolved_spec_hash="spec", idempotency_key="search"), CONTEXT)
    result = await call(provider, "remember_memory", {"content": "长期使用中文", "kind": "preference"}, run, "remember")
    memory_id = result.content[0].value["memory_ids"][0]
    key = run.run_id + ":automatic-memory-recall"
    found = (await call(provider, "search_memory", {"query":"中文"}, run, key)).content[0].value
    assert found["effective_memories"][0]["memory_id"] == memory_id
    assert found["effective_memories"][0]["summary"] == "长期使用中文"
    assert found["historical_evidence"] == []
    service.profile_versions[run.run_id] = frozenset({(memory_id, 1)})
    assert (await call(provider, "search_memory", {"query":"中文"}, run, "second:automatic-memory-recall")).content[0].value["effective_memories"] == []
    await provider.executor.release_run(run.run_id)
    assert run.run_id not in service.profile_versions
    assert run.run_id not in service.recalled_versions


async def test_registered_semantic_bundle_reuses_standard_tools_and_owns_search(store, tmp_path, monkeypatch):
    from sagents.v2.contracts.commands import InputItem
    from sagents.v2.contracts.items import TextBlock
    from sagents.v2.model.contracts import ModelEventKind, ModelResponse, ModelStreamEvent
    from sagents.v2.package.presets import BuiltinPackageFactory
    from sagents.v2.package.manifest.runtime import CapabilitySelection
    from sagents.v2.testing.plugins.scripted_model import ScriptedModelProvider, ScriptedModelStep
    from tests.sagents.v2.sdk_fixture import build_registered_package
    from tests.sagents.v2.model_fixture import TEST_MODELS
    from sagents.v2.memory.plugins.semantic.tools import SemanticMemoryToolPlugin
    closed = []
    original_close = SemanticMemoryToolPlugin.close
    async def close_with_observation(plugin):
        await original_close(plugin)
        closed.append((plugin.environment.run_id, plugin.environment.memory_service))
    monkeypatch.setattr(SemanticMemoryToolPlugin, "close", close_with_observation)
    package = BuiltinPackageFactory.create("assistant", package_id="semantic.bundle")
    name = package.entrypoint.agent
    definition = package.agents[name]
    package = package.model_copy(update={"agents": {name: definition.model_copy(update={
        "tools": ("search_memory", "get_memory", "todo_read"),
        "memory": definition.memory.model_copy(update={"recall": True, "auto_write": False}),
    })}, "runtime": package.runtime.model_copy(update={"capabilities": {
        **package.runtime.capabilities,
        "execution.binding": CapabilitySelection(plugin="sage.execution.binding.local-workspace",
            config={"workspace":str(tmp_path / "workspace"), "policy":{"process":{"enabled":False}}}),
        "memory.provider": CapabilitySelection(plugin="sage.memory.managed-sqlite",config={"root":str(store.root)}),
        "memory.engine": CapabilitySelection(plugin="sage.memory.engine.semantic"),
        "memory.recall-query": CapabilitySelection(plugin="sage.memory.recall-query.direct"),
        "context.segment-provider": CapabilitySelection(plugin="sage.context.memory-profile"),
        "tool.provider": CapabilitySelection(plugin="sage.memory.tools.semantic"),
        "tool.selection-policy": CapabilitySelection(plugin="sage.tool-selection.direct"),
        "agent.continuation-policy": CapabilitySelection(plugin="sage.agent.continuation.deterministic"),
    }})})
    model = ScriptedModelProvider((ScriptedModelStep(events=(ModelStreamEvent(
        kind=ModelEventKind.COMPLETED,
        response=ModelResponse(response_id="bundle", text="ok", finish_reason="stop")),)),))
    application = await build_registered_package(tmp_path / "app", package=package, models=TEST_MODELS, model=model)
    try:
        loaded = application.loaded_agents[0]
        stream = await application.entrypoint().run_stream(StartRun(agent_id=loaded.id,
            resolved_spec_hash=loaded.composition_hash, idempotency_key="bundle",
            input=(InputItem(role="user",content=(TextBlock(text="中文偏好"),)),)), CONTEXT, agent=loaded)
        run = await stream.wait()
        assert run.state.value == "completed"
        names = [tool.name for tool in model.requests[0].tools]
        assert names.count("search_memory") == 1
        assert {"get_memory", "todo_read"} <= set(names)
        events = await application.service("session.access").read_events(run.run_id, CONTEXT)
        from sagents.v2.contracts.events import ItemEventData
        from sagents.v2.contracts.items import ToolResultItemData
        results = [event.data.item.data for event in events
                   if isinstance(event.data, ItemEventData) and event.data.item is not None
                   and isinstance(event.data.item.data, ToolResultItemData)]
        assert any("effective_memories" in block.value for result in results for block in result.content
                   if hasattr(block, "value"))
        assert any(run_id == run.run_id for run_id, _ in closed)
        assert all(run.run_id not in service.profile_versions and run.run_id not in service.recalled_versions
                   for _, service in closed)
    finally:
        await application.close()


async def test_model_tool_snapshot_becomes_effective_only_after_canonical_publication(store):
    from sagents.v2.agent import AgentLoopEngine
    from sagents.v2.agent.policy import ApprovalStrategy, DefaultToolPolicy
    from sagents.v2.context import DefaultContextAssembler
    from sagents.v2.contracts.commands import InputItem
    from sagents.v2.contracts.items import TextBlock
    from sagents.v2.contracts.session_commit import ProposeSessionCommit, PublishSessionCommit
    from sagents.v2.model.contracts import ModelEventKind, ModelResponse, ModelStreamEvent, ModelToolCall
    from sagents.v2.runtime.kernel import HarnessRuntime
    from sagents.v2.runtime.session import EphemeralSessionStore
    from sagents.v2.sagent import SAgent
    from sagents.v2.testing.plugins.scripted_model import ScriptedModelProvider, ScriptedModelStep
    runtime = HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({"plugin":"sage.memory.engine.semantic","manifest_hash":"test","entrypoint":"agent",
        "agents":{"agent":{"recall":True,"auto_write":True,"scope":"agent"}}}))
    service = SemanticMemoryService(store,engine=SemanticMemoryEngine(store),session_store=runtime.session_store)
    provider = semantic_tool_provider(SimpleNamespace(memory_service=service))
    model = ScriptedModelProvider((
        ScriptedModelStep(events=(ModelStreamEvent(kind=ModelEventKind.COMPLETED,response=ModelResponse(response_id="first",text="",finish_reason="tool_calls",
            tool_calls=(ModelToolCall(tool_call_id="remember",name="remember_memory",arguments={"content":"持续中文回答","kind":"preference"}),))),)),
        ScriptedModelStep(events=(ModelStreamEvent(kind=ModelEventKind.COMPLETED,response=ModelResponse(response_id="last",text="待发布",finish_reason="stop")),)),
    ))
    loop = AgentLoopEngine(runtime=runtime,model=model,tool_catalog=provider.catalog,tool_executor=provider.executor,
                          context_assembler=DefaultContextAssembler(),tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE))
    agent = SAgent._from_composition(runtime=runtime,driver_factory=lambda run_id:loop,memory_service=service)
    stream = await agent.run_stream(StartRun(agent_id="agent",input=(InputItem(role="user",content=(TextBlock(text="请记住偏好"),)),),
        resolved_spec_hash="spec",idempotency_key="snapshot",session_concurrency_mode="snapshot_isolated"),CONTEXT)
    async for _ in stream.events:
        pass
    run = await stream.wait()
    assert run.state.value == "completed"
    scope = await service.scope_for_run(run.run_id,CONTEXT)
    assert not await store.profile_records(scope,limit=10)
    proposal = await agent.propose_session_commit(ProposeSessionCommit(run_id=run.run_id,expected_run_revision=run.revision,idempotency_key="propose"),CONTEXT)
    head = await runtime.session_store.get_session(run.session_id)
    published = await agent.publish_session_commit(PublishSessionCommit(proposal_id=proposal.proposal_id,expected_proposal_revision=proposal.revision,
        expected_session_revision=head.revision,idempotency_key="publish"),CONTEXT)
    assert published.status.value == "published"
    assert (await store.profile_records(scope,limit=10))[0].content == "持续中文回答"
