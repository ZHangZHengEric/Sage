from dataclasses import replace

import pytest

from sagents.v2.contracts.items import JsonBlock
from sagents.v2.model.contracts import ModelMessage, ModelToolCall
from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.plugins.selection_search import SearchToolSelectionPolicy
from sagents.v2.tool.selection import ToolSearchRequest, ToolSelectionRequest


def definition(name, description):
    return ToolDefinition(name=name, description=description, input_schema={
        "type": "object", "properties": {"query": {"type": "string"}},
    })


TOOLS = (
    definition("tool_search", "discover tools"),
    definition("tool_expand_tools", "expand tool names"),
    definition("file_read", "read file content"),
    definition("schedule_create", "create scheduled automation 定时任务"),
)


def search_messages(names, *, run_id="run_1", source="tool_search"):
    return (
        ModelMessage(role="assistant", tool_calls=(ModelToolCall(
            tool_call_id="search_call", name=source, arguments={"query": "schedule"},
        ),)),
        ModelMessage(role="tool", tool_call_id="search_call", content=(JsonBlock(value={
            "tools": [{"name": name} for name in names],
        }),), metadata={"sage.tool_search": {
            "version": 1, "owner_run_id": run_id, "tools": list(names),
        }}),
    )


def names(result):
    return tuple(tool.name for tool in result.tools)


def test_small_catalog_starts_with_only_search_and_explicit_direct_tools():
    policy = SearchToolSelectionPolicy()
    request = ToolSelectionRequest(run_id="run_1", tools=TOOLS, direct_tools=("file_read",))
    assert names(policy.select(request)) == ("file_read", "tool_search")
    assert policy.select(request).hidden_tool_index == ()
    assert policy.expanded_tools("run_1") == ()
    assert policy.expand_tools(run_id="run_1", names=("schedule_create",))["status"] == "error"


def test_visibility_follows_final_context_not_run_accumulation():
    policy = SearchToolSelectionPolicy()
    request = ToolSelectionRequest(run_id="run_1", tools=TOOLS,
                                   messages=search_messages(["schedule_create"]))
    assert names(policy.select(request)) == ("tool_search",)
    assert names(policy.select_for_context(request)) == ("schedule_create", "tool_search")
    assert names(policy.select_for_context(replace(request, messages=()))) == ("tool_search",)
    assert names(policy.select_for_context(replace(request, tools=TOOLS[:3]))) == ("tool_search",)


@pytest.mark.parametrize("messages", [
    search_messages(["schedule_create"], run_id="another_run"),
    search_messages(["schedule_create"], source="file_read"),
    search_messages(["schedule_create"])[1:],
])
def test_unrelated_or_unpaired_search_metadata_does_not_load_tools(messages):
    policy = SearchToolSelectionPolicy()
    assert names(policy.select_for_context(ToolSelectionRequest(
        run_id="run_1", tools=TOOLS, messages=messages,
    ))) == ("tool_search",)


@pytest.mark.asyncio
async def test_search_prioritizes_hidden_matches_before_limiting_and_reuses_the_index():
    policy = SearchToolSelectionPolicy()
    direct = definition("file_read", "read a file")
    found = definition("file_write", "write a file")
    hidden = definition("archive", "store a file")
    request = ToolSearchRequest(
        run_id="run_1", tools=(found, direct, hidden), query="file", limit=1,
        visible_tools=frozenset({direct.name, found.name}),
    )
    result = await policy.search(request)
    assert result.tools == (hidden,) and result.truncated
    index = policy._indexes[request.run_id]
    full = await policy.search(replace(request, limit=3))
    assert full.tools == (hidden, direct, found) and not full.truncated
    # Once the search result leaves the window, file_write is undiscovered again.
    reduced = await policy.search(replace(request, visible_tools=frozenset({direct.name})))
    assert reduced.tools == (found,)
    assert policy._indexes[request.run_id] is index


@pytest.mark.asyncio
async def test_exact_name_returns_only_the_authorized_match_even_when_visible():
    policy = SearchToolSelectionPolicy()
    target = definition("file_read", "read a file")
    related = definition("file_inspect", "uses file_read")
    request = ToolSearchRequest(
        run_id="run_1", tools=(target, related), query="file_read",
        visible_tools=frozenset({target.name}),
    )
    exact = await policy.search(request)
    assert exact.tools == (target,) and not exact.truncated
    assert (await policy.search(replace(request, tools=(related,)))).tools == (related,)


@pytest.mark.asyncio
async def test_search_ranks_metadata_and_reuses_index_until_catalog_changes():
    policy = SearchToolSelectionPolicy()
    request = ToolSearchRequest(run_id="run_1", tools=TOOLS, query="scheduled automation", limit=1)
    result = await policy.search(request)
    assert tuple(tool.name for tool in result.tools) == ("schedule_create",)
    index = policy._indexes["run_1"]
    assert (await policy.search(replace(request, query="定时任务"))).tools[0].name == "schedule_create"
    assert policy._indexes["run_1"] is index
    assert (await policy.search(replace(request, query="unrelatedxyz"))).tools == ()
    assert (await policy.search(replace(request, tools=TOOLS[:3]))).tools == ()
    assert policy._indexes["run_1"] is not index
    policy.release_run("run_1")
    assert "run_1" not in policy._indexes


@pytest.mark.asyncio
@pytest.mark.parametrize("query,limit", [(" ", 8), ("x" * 1025, 8), ("file", 0), ("file", 17)])
async def test_search_rejects_invalid_input(query, limit):
    with pytest.raises(ValueError):
        await SearchToolSelectionPolicy().search(ToolSearchRequest(
            run_id="run_1", tools=TOOLS, query=query, limit=limit,
        ))


def test_search_cannot_enable_expansion_as_a_direct_tool():
    with pytest.raises(ValueError):
        SearchToolSelectionPolicy({"direct_tools": ["tool_expand_tools"]})


@pytest.mark.asyncio
async def test_explicit_direct_selection_overrides_the_provider_deferred_default():
    class DeferredDefinition(ToolDefinition):
        @property
        def defer_loading(self):
            return True

    target = DeferredDefinition(name="schedule_create", description="scheduled automation", input_schema={})
    policy = SearchToolSelectionPolicy()
    request = ToolSelectionRequest(run_id="run_1", tools=(TOOLS[0], target), direct_tools=(target.name,))
    assert names(policy.select(request)) == (target.name, "tool_search")
    assert (await policy.search(ToolSearchRequest(
        run_id="run_1", tools=request.tools, query="scheduled automation",
    ))).tools == (target,)
    assert names(policy.select_for_context(replace(
        request, messages=search_messages([target.name]),
    ))) == (target.name, "tool_search")


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [True, False])
async def test_search_step_skips_redundant_window_scan_and_old_strategy_keeps_it(search):
    from sagents.v2.agent.step_request import DefaultAgentStepRequestBuilder
    from sagents.v2.tool import DirectToolSelectionPolicy
    from sagents.v2.tool.plugins.ephemeral import InMemoryToolCatalog
    from tests.sagents.v2.test_agent_step_request_matrix import _command, PassthroughContextAssembler

    class CountingContext(PassthroughContextAssembler):
        window_calls = 0

        async def windowed_ledger(self, command, messages, **options):
            self.window_calls += 1
            return messages

    context = CountingContext()
    builder = DefaultAgentStepRequestBuilder(
        context_assembler=context, tool_catalog=InMemoryToolCatalog(TOOLS),
        tool_selection_policy=SearchToolSelectionPolicy() if search else DirectToolSelectionPolicy(),
    )
    await builder.prepare(
        command=_command(None), run_id="run_1", turn_id="turn_1", step_id="step_1",
        messages=(), pending_continuation_reason=None, language="en",
    )
    assert context.window_calls == (0 if search else 1)
