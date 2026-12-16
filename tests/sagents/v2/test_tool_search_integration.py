import pytest

from sagents.v2.agent.factory import AgentCompositionFactory
from sagents.v2.context import DefaultContextAssembler
from sagents.v2.contracts.run_state import RunState
from sagents.v2.model.contracts import ModelToolCall
from sagents.v2.testing.plugins.scripted_model import ScriptedModelProvider, ScriptedModelStep
from sagents.v2.tool.composite import FilteredToolCatalog
from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.plugins.discovery import ToolDiscoveryProvider
from sagents.v2.tool.plugins.selection_search import SearchToolSelectionPolicy
from tests.sagents.v2.test_agent_loop_matrix import CONTEXT, completed, setup_loop, tool_handler


TARGET = ToolDefinition(name="schedule_create", description="create scheduled daily automation",
                        input_schema={"type": "object", "properties": {"query": {"type": "string"}},
                                      "required": ["query"]})
SECRET = ToolDefinition(name="secret_schedule", description="create scheduled daily automation",
                        input_schema={})


class ContextWithoutSearch(DefaultContextAssembler):
    async def prepare_messages(self, command, messages, **options):
        prepared = await super().prepare_messages(command, messages, **options)
        used = any(call.name == TARGET.name for message in prepared for call in message.tool_calls)
        if not used:
            return prepared
        return tuple(message for message in prepared
                     if not message.metadata.get("sage.tool_search")
                     and not any(call.name == "tool_search" for call in message.tool_calls))


@pytest.mark.asyncio
async def test_repeated_search_loads_new_matches_before_direct_and_previously_found_tools():
    def search(call_id):
        return ScriptedModelStep(events=(completed(calls=(ModelToolCall(
            tool_call_id=call_id, name="tool_search", arguments={"query": "schedule", "limit": 1},
        ),)),))

    direct = TARGET.model_copy(update={"name": "schedule_check"})
    other = TARGET.model_copy(update={"name": "schedule_list"})
    model = ScriptedModelProvider((search("first"), search("second"), ScriptedModelStep(events=(completed("done"),))))
    runtime, handle, original, executor = await setup_loop(model, tools=(direct, TARGET, other))
    loop = AgentCompositionFactory(runtime).create_engine(
        model=model, tool_catalog=original.tool_catalog, tool_executor=executor,
        context_assembler=original.context_assembler, tool_selection_policy=SearchToolSelectionPolicy(),
        direct_tools=(direct.name,),
    )
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert [{tool.name for tool in request.tools} for request in model.requests] == [
        {"tool_search", direct.name},
        {"tool_search", direct.name, TARGET.name},
        {"tool_search", direct.name, TARGET.name, other.name},
    ]


@pytest.mark.asyncio
async def test_factory_search_loads_only_granted_tools_and_final_context_can_drop_them():
    def initial(request):
        assert [tool.name for tool in request.tools] == ["tool_search"]

    def loaded(request):
        assert [tool.name for tool in request.tools] == [TARGET.name, "tool_search"]
        assert request.tools[0].input_schema == TARGET.input_schema
        assert any(message.metadata.get("sage.tool_search") for message in request.messages)

    model = ScriptedModelProvider((
        ScriptedModelStep(assertion=initial, events=(completed(calls=(ModelToolCall(
            tool_call_id="search_1", name="tool_search", arguments={"query": "scheduled automation"},
        ),)),)),
        ScriptedModelStep(assertion=loaded, events=(completed(calls=(ModelToolCall(
            tool_call_id="create_1", name=TARGET.name, arguments={"query": "daily report"},
        ),)),)),
        ScriptedModelStep(assertion=initial, events=(completed("done"),)),
    ))
    policy = SearchToolSelectionPolicy()
    runtime, handle, original, executor = await setup_loop(
        model, tools=(TARGET, SECRET), handlers={TARGET.name: tool_handler}, tool_selection_policy=policy,
    )
    loop = AgentCompositionFactory(runtime).create_engine(
        model=model, tool_catalog=FilteredToolCatalog(original.tool_catalog, (TARGET.name,)),
        tool_executor=executor, context_assembler=ContextWithoutSearch(history_reader=runtime.session_store),
        tool_selection_policy=policy,
    )
    result = await loop.execute(handle.run_id, CONTEXT)
    assert result.state == RunState.COMPLETED
    assert len(model.requests) == 3
    assert [call.tool_name for call in executor.calls] == [TARGET.name]


@pytest.mark.asyncio
async def test_search_and_expansion_are_not_injected_for_llm_policy():
    from sagents.v2.tool.plugins.selection_llm import LLMToolSelectionPolicy

    model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
    policy = LLMToolSelectionPolicy()
    runtime, handle, original, executor = await setup_loop(
        model, tools=(TARGET,), handlers={TARGET.name: tool_handler}, tool_selection_policy=policy,
    )
    loop = AgentCompositionFactory(runtime).create_engine(
        model=model, tool_catalog=original.tool_catalog, tool_executor=executor,
        context_assembler=original.context_assembler, tool_selection_policy=policy,
    )
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert [tool.name for tool in model.requests[0].tools] == [TARGET.name]


@pytest.mark.asyncio
async def test_duplicate_search_tool_is_reported_before_sampling():
    from sagents.v2.contracts.errors import SageV2Error

    model = ScriptedModelProvider(())
    existing = ToolDefinition(name="tool_search", description="external search", input_schema={})
    runtime, handle, original, executor = await setup_loop(model, tools=(existing,))
    loop = AgentCompositionFactory(runtime).create_engine(
        model=model, tool_catalog=original.tool_catalog, tool_executor=executor,
        context_assembler=original.context_assembler, tool_selection_policy=SearchToolSelectionPolicy(),
    )
    with pytest.raises(SageV2Error, match="multiple catalogs"):
        await loop.tool_catalog.list_tools(run_id=handle.run_id)


@pytest.mark.asyncio
async def test_successful_search_survives_approval_and_new_engine_without_searching_again():
    from sagents.v2.tool.contracts import SideEffectLevel
    from tests.sagents.v2.test_agent_loop_matrix import _pending_interaction, _approval_reply

    target = TARGET.model_copy(update={"side_effect_level": SideEffectLevel.WRITE, "requires_approval": True})

    def loaded(request):
        assert TARGET.name in [tool.name for tool in request.tools]

    model = ScriptedModelProvider((
        ScriptedModelStep(events=(completed(calls=(ModelToolCall(
            tool_call_id="search_restart", name="tool_search", arguments={"query": "scheduled automation"},
        ),)),)),
        ScriptedModelStep(assertion=loaded, events=(completed(calls=(ModelToolCall(
            tool_call_id="create_restart", name=target.name, arguments={"query": "daily report"},
        ),)),)),
        ScriptedModelStep(assertion=loaded, events=(completed("done"),)),
    ))
    runtime, handle, original, executor = await setup_loop(
        model, tools=(target,), handlers={target.name: tool_handler},
    )
    factory = AgentCompositionFactory(runtime)
    def engine(policy):
        return factory.create_engine(
            model=model, tool_catalog=original.tool_catalog, tool_executor=executor,
            context_assembler=original.context_assembler, tool_selection_policy=policy,
        )

    suspended = await engine(SearchToolSelectionPolicy()).execute(handle.run_id, CONTEXT)
    assert suspended.state == RunState.SUSPENDED
    suspension, interaction = await _pending_interaction(runtime, suspended)
    await runtime.reply_interaction(_approval_reply(
        handle.run_id, suspended, suspension, interaction, "approve_once", "search_approval",
    ), CONTEXT)
    fresh = SearchToolSelectionPolicy()
    assert (await engine(fresh).resume(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    assert len(model.requests) == 3
    assert len(executor.calls) == 1
    assert fresh._indexes == {}, "recovery uses the committed search result, not another query"


@pytest.mark.asyncio
async def test_discovery_provider_releases_its_run_index_without_recursive_owner_cleanup():
    from sagents.v2.tool.selection import ToolSearchRequest

    policy = SearchToolSelectionPolicy()
    async def catalog(run_id):
        return (TARGET,)
    provider = ToolDiscoveryProvider(policy, catalog)
    await policy.search(ToolSearchRequest(run_id="run_release", tools=(TARGET,), query="scheduled"))
    assert "run_release" in policy._indexes
    await provider.release_run("run_release")
    assert "run_release" not in policy._indexes
