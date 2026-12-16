"""Official Tool-selection plugin: expose eager Tools without a count limit."""

from __future__ import annotations

from sagents.v2.tool.plugins._shared.state import ToolSelectionState
from sagents.v2.tool.selection import (
    ToolSelectionRequest,
    ToolSelectionResult,
)


class DirectToolSelectionPolicy(ToolSelectionState):
    """Expose every eager Tool; deferred definitions require explicit expansion."""

    plugin_id = "sage.tool-selection.direct"
    name = "Show all Tools"
    description = (
        "Sends every eager policy-allowed Tool to the model; deferred Tools are expanded explicitly."
    )

    def __init__(self, config: dict | None = None) -> None:
        super().__init__({})

    def select(self, request: ToolSelectionRequest) -> ToolSelectionResult:
        self._remember_catalog(request.run_id, request.tools)
        return self._result(request, request.tools, "direct")
