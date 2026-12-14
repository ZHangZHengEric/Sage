"""Opt-in official tool bundle with workspace file and Session history search."""

from itertools import zip_longest
from typing import Any

from pydantic import Field

from sagents.v2.contracts.common import StrictModel
from sagents.v2.memory.plugins.workspace_memory.index import WorkspaceIndex
from sagents.v2.runtime.framework_phases import measure_framework_phase
from sagents.v2.runtime.extensions import (
    CapabilityOffer,
    ExtensionDependency,
    ExtensionDescriptor,
    ExtensionScope,
)
from sagents.v2.tool import SideEffectLevel, ToolInvocation, tool
from sagents.v2.tool.composite import (
    CompositeToolCatalog,
    ExcludingToolCatalog,
    RoutedToolExecutor,
)
from sagents.v2.tool.decorated import DecoratedToolProvider
from sagents.v2.tool.plugins.official import OfficialToolPlugin
from sagents.v2.tool.official.memory import MemoryTools


class WorkspaceMemoryConfig(StrictModel):
    max_entries: int = Field(default=100000, ge=1, le=100000)
    max_files: int = Field(default=10000, ge=1, le=10000)
    max_file_bytes: int = Field(default=256 * 1024, ge=1, le=8 * 1024 * 1024)
    max_total_bytes: int = Field(default=64 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)


class WorkspaceMemoryTools:
    def __init__(self, runtime, config):
        self.runtime = runtime
        self.index = WorkspaceIndex(runtime, config)

    @tool(
        description=("Search long-term Memory and omitted Session history, plus text files in the current workspace. "
                     "Returns the original memory results with file paths, line ranges and excerpts."),
        side_effect_level=SideEffectLevel.READ,
    )
    async def search_memory(
        self, query: str, top_k: int = 5, session_id: str | None = None,
        invocation: ToolInvocation | None = None,
    ) -> dict[str, Any]:
        memory = await MemoryTools(self.runtime).search_memory(
            query, top_k=top_k, session_id=session_id, invocation=invocation,
        )
        limit = max(1, min(top_k, 100))
        with measure_framework_phase("workspace_memory_search_wall"):
            workspace_results, scan = await self.index.search(query, limit, invocation)
        # Keep the original ranking intact. File scores belong to a separate
        # corpus, so interleave rather than compare them with memory scores.
        combined = [hit for pair in zip_longest(memory["results"], workspace_results)
                    for hit in pair if hit is not None][:limit]
        return {**memory, "results": combined, "workspace_results": workspace_results,
                "workspace_scan": scan}

    async def release_run(self, run_id):
        if run_id == self.runtime.sandbox.ref.owner_run_id:
            await self.index.close()


class WorkspaceMemoryToolPlugin:
    plugin_id = "sage.tool.workspace-memory"
    descriptor = ExtensionDescriptor(
        plugin_id=plugin_id, name="Memory and workspace search tools", version="2.2.0",
        description="Official tools retaining long-term and Session memory recall with bounded workspace text search.",
        provides=(CapabilityOffer(capability="tool.provider", api_version="2", name="workspace-memory",
                                  features=("tool.cancel", "tool.release-run")),),
        dependencies=(ExtensionDependency(capability="execution.tool-runtime"),),
        supported_scopes=frozenset({ExtensionScope.RUN}), default_scope=ExtensionScope.RUN,
        config_schema=WorkspaceMemoryConfig.model_json_schema(), built_in=True,
    )

    def __init__(self, runtime, **config):
        for method in ("scan_paths", "index_entry", "authorize_index"):
            if not callable(getattr(runtime.sandbox.filesystem, method, None)):
                raise TypeError(f"workspace memory requires sandbox filesystem.{method}")
        self.runtime = runtime
        self.tools = WorkspaceMemoryTools(runtime, WorkspaceMemoryConfig(**config))
        official = OfficialToolPlugin(runtime)
        workspace = DecoratedToolProvider(self.tools)
        self.catalog = CompositeToolCatalog((
            ExcludingToolCatalog(official.catalog, {"search_memory"}), workspace,
        ))
        routes = {definition.name: official.executor for definition in official.definitions
                  if definition.name != "search_memory"}
        routes.update({definition.name: workspace for definition in workspace.definitions})
        self.executor = RoutedToolExecutor(routes)

    async def close(self):
        await self.tools.index.close()
