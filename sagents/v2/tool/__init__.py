"""SAgents V2 module for tool/__init__.py."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sagents.v2.tool.metadata import builtin_tool_definitions as builtin_tool_definitions
    from sagents.v2.tool.plugins.selection_direct import DirectToolSelectionPolicy as DirectToolSelectionPolicy
    from sagents.v2.tool.plugins.ephemeral import EphemeralToolPlugin as EphemeralToolPlugin
    from sagents.v2.tool.plugins.ephemeral import InMemoryToolCatalog as InMemoryToolCatalog
    from sagents.v2.tool.plugins.ephemeral import InMemoryToolExecutor as InMemoryToolExecutor
    from sagents.v2.tool.plugins.selection_llm import LLMToolSelectionPolicy as LLMToolSelectionPolicy
    from sagents.v2.tool.plugins.selection_lexical import LexicalToolSelectionPolicy as LexicalToolSelectionPolicy
    from sagents.v2.tool.plugins.a2a import A2AAgentConfig as A2AAgentConfig
    from sagents.v2.tool.plugins.a2a import A2AToolPlugin as A2AToolPlugin
    from sagents.v2.tool.plugins.mcp import McpServerConfig as McpServerConfig
    from sagents.v2.tool.plugins.mcp import McpToolPlugin as McpToolPlugin
    from sagents.v2.tool.mcp_session_pool import McpSessionPool as McpSessionPool
    from sagents.v2.tool.plugins.selection_recent import RecentToolSelectionPolicy as RecentToolSelectionPolicy


from sagents.v2._lazy import exported_names, resolve_export

from sagents.v2.tool.contracts import (
    CancelSemantics,
    IdempotencyStrategy,
    ReconcileResult,
    ReconcileState,
    ResumeStrategy,
    SideEffectLevel,
    ToolCall,
    ToolCancellationResult,
    ToolCancellationState,
    ToolDefinition,
    ToolExecutionResult,
)
from sagents.v2.tool.composite import (
    CompositeToolCatalog,
    CompositeToolExecutor,
    ExcludingToolCatalog,
    FilteredToolCatalog,
    InvocationGrantToolCatalog,
    RoutedToolExecutor,
)
from sagents.v2.tool.provider import (
    CancellableToolExecutor,
    RunScopedToolState,
    ToolCatalog,
    ToolProvider,
    ToolExecutor,
)
from sagents.v2.tool.decorators import decorated_tool_definition, tool
from sagents.v2.tool.decorated import DecoratedToolProvider, ToolInvocation
from sagents.v2.tool.localization import (
    localize_tool_definition,
    normalize_tool_language,
)
from sagents.v2.tool.plugins._shared.selection import DEFAULT_ALWAYS_VISIBLE_TOOLS
from sagents.v2.tool.selection import (
    ToolSelectionConfig,
    ToolSelectionPolicy,
    ToolSelectionPrepareContext,
    ToolSelectionRequest,
    ToolSelectionResult,
    ToolSearchPolicy,
    ToolSearchRequest,
    ToolSearchResult,
)

_LAZY_EXPORTS = {
    "ToolDiscoveryProvider": ("sagents.v2.tool.plugins.discovery", "ToolDiscoveryProvider"),
    "SearchToolSelectionPolicy": ("sagents.v2.tool.plugins.selection_search", "SearchToolSelectionPolicy"),
    "builtin_tool_definitions": ("sagents.v2.tool.metadata", "builtin_tool_definitions"),
    "DirectToolSelectionPolicy": (
        "sagents.v2.tool.plugins.selection_direct",
        "DirectToolSelectionPolicy",
    ),
    "EphemeralToolPlugin": ("sagents.v2.tool.plugins.ephemeral", "EphemeralToolPlugin"),
    "InMemoryToolCatalog": ("sagents.v2.tool.plugins.ephemeral", "InMemoryToolCatalog"),
    "InMemoryToolExecutor": (
        "sagents.v2.tool.plugins.ephemeral",
        "InMemoryToolExecutor",
    ),
    "LLMToolSelectionPolicy": (
        "sagents.v2.tool.plugins.selection_llm",
        "LLMToolSelectionPolicy",
    ),
    "LexicalToolSelectionPolicy": (
        "sagents.v2.tool.plugins.selection_lexical",
        "LexicalToolSelectionPolicy",
    ),
    "A2AAgentConfig": ("sagents.v2.tool.plugins.a2a", "A2AAgentConfig"),
    "A2AToolPlugin": ("sagents.v2.tool.plugins.a2a", "A2AToolPlugin"),
    "McpServerConfig": ("sagents.v2.tool.plugins.mcp", "McpServerConfig"),
    "McpToolPlugin": ("sagents.v2.tool.plugins.mcp", "McpToolPlugin"),
    "McpSessionPool": ("sagents.v2.tool.mcp_session_pool", "McpSessionPool"),
    "RecentToolSelectionPolicy": (
        "sagents.v2.tool.plugins.selection_recent",
        "RecentToolSelectionPolicy",
    ),
}

__all__ = [
    "CancelSemantics",
    "CancellableToolExecutor",
    "CompositeToolCatalog",
    "CompositeToolExecutor",
    "DecoratedToolProvider",
    "EphemeralToolPlugin",
    "ExcludingToolCatalog",
    "FilteredToolCatalog",
    "InvocationGrantToolCatalog",
    "IdempotencyStrategy",
    "InMemoryToolCatalog",
    "InMemoryToolExecutor",
    "ReconcileResult",
    "ReconcileState",
    "ResumeStrategy",
    "RoutedToolExecutor",
    "RunScopedToolState",
    "SideEffectLevel",
    "ToolCall",
    "ToolCancellationResult",
    "ToolCancellationState",
    "ToolCatalog",
    "ToolProvider",
    "ToolDefinition",
    "builtin_tool_definitions",
    "ToolExecutionResult",
    "ToolExecutor",
    "ToolInvocation",
    "decorated_tool_definition",
    "tool",
    "A2AAgentConfig",
    "A2AToolPlugin",
    "McpServerConfig",
    "McpToolPlugin",
    "localize_tool_definition",
    "normalize_tool_language",
    "DEFAULT_ALWAYS_VISIBLE_TOOLS",
    "DirectToolSelectionPolicy",
    "LLMToolSelectionPolicy",
    "LexicalToolSelectionPolicy",
    "RecentToolSelectionPolicy",
    "ToolSelectionConfig",
    "ToolSelectionPolicy",
    "ToolSelectionPrepareContext",
    "ToolSelectionRequest",
    "ToolSelectionResult",
    "SearchToolSelectionPolicy",
    "ToolDiscoveryProvider",
    "ToolSearchPolicy",
    "ToolSearchRequest",
    "ToolSearchResult",
]


def __getattr__(name: str):
    return resolve_export(name, _LAZY_EXPORTS, globals())


def __dir__() -> list[str]:
    return exported_names(_LAZY_EXPORTS, globals())
