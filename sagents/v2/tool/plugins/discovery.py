"""Runtime discovery tool bound to an already authorized catalog reader."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sagents.v2.contracts.items import JsonBlock
from sagents.v2.tool.contracts import ToolDefinition, ToolExecutionResult
from sagents.v2.tool.decorated import DecoratedToolProvider, ToolInvocation
from sagents.v2.tool.decorators import tool
from sagents.v2.tool.selection import ToolSearchPolicy, ToolSearchRequest, search_visible_tools

CatalogReader = Callable[[str], Awaitable[tuple[ToolDefinition, ...]]]


class _DiscoveryTools:
    def __init__(self, policy: ToolSearchPolicy, catalog_reader: CatalogReader) -> None:
        self.policy = policy
        self.catalog_reader = catalog_reader

    @tool(
        description=("Search available tools by capability. Matching tools become callable with their "
                     "full parameter schemas in the next request while this search result remains in context. "
                     "Use this tool when you need an ability not provided upfront."),
        input_schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 1024},
                "limit": {"type": "integer", "minimum": 1, "maximum": 16, "default": 8},
            },
            "required": ["query"],
        },
        plan_safe=True,
    )
    async def tool_search(self, query: str, invocation: ToolInvocation, limit: int = 8) -> ToolExecutionResult:
        call = invocation.call
        catalog = await self.catalog_reader(call.owner_run_id)
        result = await self.policy.search(ToolSearchRequest(
            run_id=call.owner_run_id, tools=catalog, query=query, limit=limit,
            visible_tools=search_visible_tools.get(),
        ))
        return ToolExecutionResult(
            tool_call_id=call.tool_call_id, operation_id=call.operation_id,
            content=(JsonBlock(value={
                "tools": [{"name": definition.name, "description": definition.description[:240]}
                          for definition in result.tools],
                "truncated": result.truncated,
            }),),
            metadata={"sage.tool_search": {
                "version": 1, "owner_run_id": call.owner_run_id,
                "tools": [definition.name for definition in result.tools],
            }},
        )


    def release_run(self, run_id: str) -> None:
        self.policy.release_run(run_id)


class ToolDiscoveryProvider(DecoratedToolProvider):
    def __init__(self, policy: ToolSearchPolicy, catalog_reader: CatalogReader) -> None:
        super().__init__(_DiscoveryTools(policy, catalog_reader))
