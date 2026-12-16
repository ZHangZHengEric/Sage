import pytest

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.tool import DirectToolSelectionPolicy, LLMToolSelectionPolicy, LexicalToolSelectionPolicy, RecentToolSelectionPolicy, ToolDefinition
from sagents.v2.tool.selection import ToolSelectionPrepareContext, ToolSelectionRequest


def definition(name):
    return ToolDefinition(name=name, description=name, input_schema={"type": "object", "properties": {}})


@pytest.mark.parametrize("kind", [DirectToolSelectionPolicy, LLMToolSelectionPolicy, LexicalToolSelectionPolicy, RecentToolSelectionPolicy])
async def test_deferred_tools_are_indexed_until_expanded_even_in_small_catalogs(kind):
    deferred = definition("deferred_operation").with_deferred_loading()
    tools = (definition("file_read"), definition("tool_expand_tools"), deferred)
    policy = kind()
    await policy.prepare(ToolSelectionPrepareContext(run_id="run", tools=tools))
    request = ToolSelectionRequest(run_id="run", tools=tools)
    before = policy.select(request)
    assert {t.name for t in before.tools} == {"file_read", "tool_expand_tools"}
    assert before.hidden_tool_index == (("deferred_operation", "deferred_operation"),)
    assert before.catalog_count == 3 and before.selected_count == 2
    assert policy.expand_tools(run_id="run", names=("deferred_operation",))["status"] == "success"
    assert deferred in policy.select(request).tools
    policy.release_run("run")
    await policy.prepare(ToolSelectionPrepareContext(run_id="next", tools=tools))
    assert deferred not in policy.select(ToolSelectionRequest(run_id="next", tools=tools)).tools


def test_deferral_does_not_change_execution_or_approval_serialization():
    original = definition("operation")
    deferred = original.with_deferred_loading()
    assert deferred.defer_loading and not original.defer_loading
    assert deferred.model_dump() == original.model_dump()


def test_deferred_tools_require_an_expansion_entrypoint():
    with pytest.raises(SageV2Error) as caught:
        DirectToolSelectionPolicy().select(ToolSelectionRequest(run_id="run", tools=(definition("operation").with_deferred_loading(),)))
    assert caught.value.info.code == "tool_selection.expansion_required"
