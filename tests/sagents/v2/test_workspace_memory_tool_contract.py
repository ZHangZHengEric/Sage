"""Adding file search must preserve every existing official tool contract."""

from tests.sagents.v2.test_official_tool_provider_matrix import plugin_for


async def test_workspace_bundle_changes_only_search_description(tmp_path):
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin

    official = await plugin_for(tmp_path)
    workspace = WorkspaceMemoryToolPlugin(official.runtime)
    try:
        original = {tool.name: tool for tool in await official.catalog.list_tools(run_id="run_1")}
        extended = {tool.name: tool for tool in await workspace.catalog.list_tools(run_id="run_1")}
        assert extended.keys() == original.keys()
        for name, definition in original.items():
            actual = extended[name]
            if name == "search_memory":
                actual = actual.model_copy(update={"description": definition.description})
            assert actual == definition, name
    finally:
        await workspace.close()
