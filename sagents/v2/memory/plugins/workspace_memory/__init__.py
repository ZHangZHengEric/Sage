"""Opt-in official tool bundle with workspace file and Session history search."""

from itertools import zip_longest
from typing import Any

from pydantic import Field

from sagents.v2.contracts.common import StrictModel
from sagents.v2.memory.plugins.workspace_memory.index import WorkspaceIndex
from sagents.v2.runtime.extensions import (
    CapabilityOffer,
    ExtensionDependency,
    ExtensionDescriptor,
    ExtensionScope,
)
from sagents.v2.session_memory import SessionMemoryService
from sagents.v2.tool import SideEffectLevel, ToolInvocation, tool
from sagents.v2.tool.composite import (
    CompositeToolCatalog,
    ExcludingToolCatalog,
    RoutedToolExecutor,
)
from sagents.v2.tool.decorated import DecoratedToolProvider
from sagents.v2.tool.plugins.official import OfficialToolPlugin


async def recall_session_history(
    service: SessionMemoryService | None,
    query: str,
    limit: int,
    session_id: str | None,
    invocation: ToolInvocation | None,
) -> list[dict[str, Any]]:
    """Keep the canonical history authorization and result projection shared."""
    if service is None or invocation is None or session_id is None:
        return []
    hits = await service.recall(
        run_id=invocation.call.owner_run_id, session_id=session_id, text=query,
        limit=limit, tool_call_id=invocation.call.tool_call_id,
    )
    return [
        {
            "memory_type": "session", "memory_id": hit.record.record_id,
            "content": hit.record.content, "kind": f"conversation.{hit.record.role}",
            "score": hit.score, "reason": hit.reason, "source": hit.record.source,
            "metadata": {"session_id": hit.record.session_id, "position": hit.record.position},
        }
        for hit in hits
    ]


class WorkspaceMemoryConfig(StrictModel):
    max_entries: int = Field(default=10000, ge=1, le=100000)
    max_files: int = Field(default=1000, ge=1, le=10000)
    max_file_bytes: int = Field(default=256 * 1024, ge=1, le=8 * 1024 * 1024)
    max_total_bytes: int = Field(default=8 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)


class WorkspaceMemoryTools:
    def __init__(self, runtime, config):
        self.runtime = runtime
        self.index = WorkspaceIndex(runtime, config)

    @tool(
        description=("Search text files in the current workspace and omitted Session history. "
                     "Returns file paths, line ranges and excerpts separately from historical evidence."),
        side_effect_level=SideEffectLevel.READ,
    )
    async def search_memory(
        self, query: str, invocation: ToolInvocation, top_k: int = 5,
        session_id: str | None = None,
    ) -> dict:
        if not query.strip():
            raise ValueError("query cannot be empty")
        if len(query) > 4000:
            raise ValueError("query exceeds 4000 characters")
        limit = max(1, min(top_k, 100))
        session_results = await recall_session_history(
            self.runtime.session_memory_service, query, limit,
            session_id or invocation.call.owner_session_id, invocation,
        )
        workspace_results, scan = await self.index.search(query, limit, invocation)
        # Scores are local to each corpus. Alternate ranked groups rather than
        # pretending that independently normalized BM25 scores are comparable.
        combined = [hit for pair in zip_longest(workspace_results, session_results)
                    for hit in pair if hit is not None][:limit]
        return {"status": "success", "query": query, "results": combined,
                "workspace_results": workspace_results, "session_results": session_results,
                "workspace_scan": scan}

    async def release_run(self, run_id):
        if run_id == self.runtime.sandbox.ref.owner_run_id:
            await self.index.close()


class WorkspaceMemoryToolPlugin:
    plugin_id = "sage.tool.workspace-memory"
    descriptor = ExtensionDescriptor(
        plugin_id=plugin_id, name="Workspace and Session memory tools", version="2.2.0",
        description="Official tools with bounded workspace text search and authorized Session history recall.",
        provides=(CapabilityOffer(capability="tool.provider", api_version="2", name="workspace-memory",
                                  features=("tool.cancel", "tool.release-run")),),
        dependencies=(ExtensionDependency(capability="execution.tool-runtime"),),
        supported_scopes=frozenset({ExtensionScope.RUN}), default_scope=ExtensionScope.RUN,
        config_schema=WorkspaceMemoryConfig.model_json_schema(), built_in=True,
    )

    def __init__(self, runtime, **config):
        if not callable(getattr(runtime.sandbox.filesystem, "scan_paths", None)):
            raise TypeError("workspace memory requires SandboxFileScanner.scan_paths")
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
