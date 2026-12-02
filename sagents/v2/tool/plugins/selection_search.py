"""Optional discovery policy: tool visibility follows the final model context."""

from __future__ import annotations

import asyncio

from pydantic import Field, field_validator

from sagents.v2.contracts.common import StrictModel
from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.plugins._shared.selection import _schema_characters
from sagents.v2.tool.plugins._shared.search_index import ToolSearchIndex, search_catalog
from sagents.v2.tool.selection import (
    ToolSearchRequest, ToolSearchResult, ToolSelectionPrepareContext,
    ToolSelectionRequest, ToolSelectionResult,
)

TOOL_SEARCH_NAME = "tool_search"
TOOL_SEARCH_METADATA = "sage.tool_search"


class ToolSearchConfig(StrictModel):
    direct_tools: tuple[str, ...] = Field(
        default=(), title="Direct tools", description="Authorized tools shown before discovery.",
        json_schema_extra={"items": {"type": "string", "not": {"const": "tool_expand_tools"}}},
    )

    @field_validator("direct_tools")
    @classmethod
    def validate_direct_tools(cls, value):
        if "tool_expand_tools" in value:
            raise ValueError("search policy does not expose tool_expand_tools")
        return tuple(dict.fromkeys(value))


class SearchToolSelectionPolicy:
    plugin_id = "sage.tool-selection.search"
    name = "On-demand Tool search"
    description = "Discovers Tools locally when requested; visibility follows the current model context."

    def __init__(self, config: ToolSearchConfig | dict | None = None) -> None:
        self.config = config if isinstance(config, ToolSearchConfig) else ToolSearchConfig.model_validate(config or {})
        self._direct_names = frozenset((*self.config.direct_tools, TOOL_SEARCH_NAME))
        self._indexes: dict[str, ToolSearchIndex] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def prepare(self, context: ToolSelectionPrepareContext) -> None:
        # Index construction remains lazy; preparation never calls a model.
        self._locks.setdefault(context.run_id, asyncio.Lock())

    def select(self, request: ToolSelectionRequest) -> ToolSelectionResult:
        return self._result(request, self._eager_names(request.tools))

    def select_for_context(self, request: ToolSelectionRequest) -> ToolSelectionResult:
        search_calls = {
            call.tool_call_id
            for message in request.messages if message.role == "assistant"
            for call in message.tool_calls if call.name == TOOL_SEARCH_NAME
        }
        visible = set(self._eager_names(request.tools))
        for message in request.messages:
            if message.role != "tool" or message.tool_call_id not in search_calls:
                continue
            reference = message.metadata.get(TOOL_SEARCH_METADATA)
            if (not isinstance(reference, dict) or reference.get("version") != 1
                    or reference.get("owner_run_id") != request.run_id):
                continue
            tools = reference.get("tools")
            if isinstance(tools, list) and all(isinstance(name, str) for name in tools):
                visible.update(name for name in tools if name != "tool_expand_tools")
        return self._result(request, visible)

    def _eager_names(self, tools: tuple[ToolDefinition, ...]) -> set[str]:
        return {tool.name for tool in tools if tool.name in self._direct_names
                and not getattr(tool, "defer_loading", False)}

    def _result(self, request, names) -> ToolSelectionResult:
        selected = tuple(sorted((tool for tool in request.tools if tool.name in names),
                                key=lambda tool: tool.name))
        return ToolSelectionResult(
            tools=selected, strategy="search.context", catalog_count=len(request.tools),
            selected_count=len(selected), schema_characters=sum(_schema_characters(tool) for tool in selected),
        )

    async def search(self, request: ToolSearchRequest) -> ToolSearchResult:
        if not isinstance(request.query, str):
            raise ValueError("query must be a string")
        query = request.query.strip()
        if not query or len(query) > 1024:
            raise ValueError("query must contain 1 to 1024 characters")
        if not isinstance(request.limit, int) or isinstance(request.limit, bool) or not 1 <= request.limit <= 16:
            raise ValueError("limit must be between 1 and 16")
        eager = self._eager_names(request.tools)
        candidates = tuple(sorted((tool for tool in request.tools
                                  if tool.name not in eager and tool.name not in {TOOL_SEARCH_NAME, "tool_expand_tools"}),
                                 key=lambda tool: tool.name))
        lock = self._locks.setdefault(request.run_id, asyncio.Lock())
        async with lock:
            index, matches, truncated = await asyncio.to_thread(
                search_catalog, candidates, self._indexes.get(request.run_id), query, request.limit,
            )
            self._indexes[request.run_id] = index
        return ToolSearchResult(tools=matches, truncated=truncated)

    def expand_tools(self, *, run_id: str, names: tuple[str, ...], available_names=None) -> dict[str, object]:
        return {"status": "error", "code": "tool_selection.expansion_not_supported"}

    def expanded_tools(self, run_id: str) -> tuple[str, ...]:
        return ()

    def restore_expanded_tools(self, run_id: str, names: tuple[str, ...]) -> None:
        # Search references are restored through canonical result messages, not this field.
        if names:
            raise ValueError("search policy cannot restore legacy expansion state")

    def release_run(self, run_id: str) -> None:
        self._indexes.pop(run_id, None)
        self._locks.pop(run_id, None)
