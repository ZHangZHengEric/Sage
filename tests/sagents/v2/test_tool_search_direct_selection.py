import pytest

from sagents.v2.package.manifest.agents import AgentDefinition
from sagents.v2.package.manifest import SageManifest
from sagents.v2.tool.plugins.selection_search import SearchToolSelectionPolicy, ToolSearchConfig
from sagents.v2.tool.selection import ToolSelectionRequest, ToolSearchRequest
from tests.sagents.v2.test_tool_search import TOOLS, names


def test_search_config_contains_count_and_direct_tools_belong_to_agent():
    assert set(ToolSearchConfig.model_json_schema()["properties"]) == {"max_direct_tools"}
    assert ToolSearchConfig().max_direct_tools == 24
    definition = AgentDefinition(name="test", instructions={"inline": "test"}, tools=("file_read",), direct_tools=("file_read",))
    assert definition.direct_tools == ("file_read",)
    with pytest.raises(ValueError, match="subset"):
        AgentDefinition(name="test", instructions={"inline": "test"}, tools=("file_read",), direct_tools=("schedule_create",))
    with pytest.raises(ValueError):
        AgentDefinition(name="test", instructions={"inline": "test"}, tools=("tool_expand_tools",), direct_tools=("tool_expand_tools",))


def test_direct_tools_are_preserved_in_resolved_graph_and_empty_defaults_do_not_change_hash_input():
    manifest = SageManifest.model_validate({"metadata": {"id": "test", "name": "test", "version": "1"},
        "entrypoint": {"agent": "worker"}, "agents": {"worker": {"name": "test", "instructions": {"inline": "test"},
        "tools": ["file_read"], "direct_tools": ["file_read"]}}})
    from sagents.v2.package.manifest.resolver import CompositionResolver
    assert CompositionResolver().resolve(manifest).agents["worker"].direct_tools == ("file_read",)
    empty = AgentDefinition(name="test", instructions={"inline": "test"})
    assert "direct_tools" not in empty.model_dump(mode="json")


def test_direct_selection_is_run_input_and_count_is_enforced_without_widening_scope():
    policy = SearchToolSelectionPolicy({"max_direct_tools": 1})
    request = ToolSelectionRequest(run_id="one", tools=TOOLS, direct_tools=("file_read",))
    assert names(policy.select(request)) == ("file_read", "tool_search")
    assert names(policy.select(ToolSelectionRequest(run_id="two", tools=TOOLS))) == ("tool_search",)
    with pytest.raises(ValueError, match="max_direct_tools"):
        policy.select(ToolSelectionRequest(run_id="one", tools=TOOLS, direct_tools=("file_read", "schedule_create")))
    assert names(policy.select(ToolSelectionRequest(run_id="one", tools=TOOLS[:2], direct_tools=("file_read",)))) == ("tool_search",)


@pytest.mark.asyncio
async def test_direct_tools_remain_in_the_search_range():
    policy = SearchToolSelectionPolicy({"max_direct_tools": 1})
    assert (await policy.search(ToolSearchRequest(run_id="one", tools=TOOLS, query="read file"))).tools[0].name == "file_read"


@pytest.mark.asyncio
async def test_factory_passes_explicit_direct_tools_to_first_model_request():
    from sagents.v2.agent.factory import AgentCompositionFactory
    from sagents.v2.contracts.run_state import RunState
    from sagents.v2.testing.plugins.scripted_model import ScriptedModelProvider, ScriptedModelStep
    from tests.sagents.v2.test_tool_search_integration import TARGET
    from tests.sagents.v2.test_agent_loop_matrix import CONTEXT, completed, setup_loop

    def initial(request):
        assert {tool.name for tool in request.tools} == {"tool_search", TARGET.name}
    model = ScriptedModelProvider((ScriptedModelStep(assertion=initial, events=(completed("done"),)),))
    runtime, handle, original, executor = await setup_loop(model, tools=(TARGET,))
    loop = AgentCompositionFactory(runtime).create_engine(model=model, tool_catalog=original.tool_catalog,
        tool_executor=executor, context_assembler=original.context_assembler,
        tool_selection_policy=SearchToolSelectionPolicy({"max_direct_tools": 1}), direct_tools=(TARGET.name,))
    assert (await loop.execute(handle.run_id, CONTEXT)).state == RunState.COMPLETED
