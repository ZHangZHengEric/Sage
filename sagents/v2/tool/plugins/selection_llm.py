"""Official Tool-selection plugin: one fast-model pass per Run."""

from __future__ import annotations

from sagents.v2.model.recovery_scope import scoped_recovery

from sagents.v2.context.plugins.summarizer_model.auxiliary import stream_auxiliary_model

import json

from sagents.v2.contracts.common import new_id
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.items import TextBlock
from sagents.v2.i18n import tr
from sagents.v2.model.contracts import ModelMessage, ModelRequest
from sagents.v2.model.provider import auxiliary_model_timeout_error
from sagents.v2.tool.plugins._shared.state import ToolSelectionState
from sagents.v2.tool.plugins._shared.selection import (
    _compact_history,
    _parse_llm_tool_names,
    _recent_tool_names,
)
from sagents.v2.tool.selection import (
    ToolSelectionConfig,
    ToolSelectionPrepareContext,
    ToolSelectionRequest,
    ToolSelectionResult,
)


class LLMToolSelectionPolicy(ToolSelectionState):
    """Use the host-provided fast model once per Run."""

    plugin_id = "sage.tool-selection.llm"
    name = "LLM Tool selection"
    description = "Uses a fast model and recent context to select relevant Tools."

    def __init__(self, config: ToolSelectionConfig | dict | None = None) -> None:
        super().__init__(config)
        self._selected_by_run: dict[str, tuple[str, ...]] = {}
        self._prepared_strategy_by_run: dict[str, str] = {}

    @scoped_recovery
    async def prepare(self, context: ToolSelectionPrepareContext) -> None:
        self._remember_catalog(context.run_id, context.tools)
        tools = tuple(tool for tool in context.tools if not tool.defer_loading)
        if not tools:
            self._selected_by_run[context.run_id] = ()
            self._prepared_strategy_by_run[context.run_id] = "llm"
            return
        if len(tools) <= self.config.max_visible_tools:
            self._selected_by_run[context.run_id] = tuple(
                tool.name for tool in tools
            )
            self._prepared_strategy_by_run[context.run_id] = (
                "direct.catalog_within_limit"
            )
            return
        if context.model is None:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="tool_selection.model_missing",
                    category=ErrorCategory.VALIDATION,
                    message="LLM Tool selection requires a configured model",
                    safe_to_resume=True,
                    metadata={"plugin_id": self.plugin_id},
                )
            )
        request = ModelRequest(
            request_id=new_id("tool_selection"),
            run_id=context.run_id,
            session_id=context.session_id,
            model_binding="fast",
            messages=(
                ModelMessage(
                    role="system",
                    content=(
                        TextBlock(
                            text=tr("tool_selection.llm_system", context.language)
                        ),
                    ),
                ),
                ModelMessage(
                    role="user",
                    content=(
                        TextBlock(
                            text=tr(
                                "tool_selection.llm_request",
                                context.language,
                                max_tools=self.config.max_visible_tools,
                                history=_compact_history(context.messages),
                                tools=json.dumps(
                                    [
                                        {
                                            "name": tool.name,
                                            "description": tool.description[:240],
                                            "parameters": sorted(
                                                (
                                                    tool.input_schema.get(
                                                        "properties", {}
                                                    )
                                                    or {}
                                                ).keys()
                                            ),
                                        }
                                        for tool in tools
                                    ],
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            )
                        ),
                    ),
                ),
            ),
            max_output_tokens=None,
            response_format="json_object",
            tool_choice="none",
            metadata={"purpose": "tool_selection", "output_validation_schema": {
                "type": "object", "required": ["tools"],
                "properties": {"tools": {"type": "array", "items": {
                    "type": "string", "enum": [tool.name for tool in tools]}}},
            }},
        )
        response = None
        stream = stream_auxiliary_model(
            context.model, request, timeout_seconds=self.config.model_timeout_seconds,
            timeout_error=auxiliary_model_timeout_error(
                code="tool_selection.model_timeout", operation="LLM Tool selection",
                timeout_seconds=self.config.model_timeout_seconds, plugin_id=self.plugin_id,
            ).info,
        )
        try:
            async for event in stream:
                if event.response is not None:
                    response = event.response
        finally:
            await stream.aclose()
        try:
            names = _parse_llm_tool_names(
                response.text if response else "", tools
            )
        except (TypeError, ValueError):
            names = None
        if names is None:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="tool_selection.model_output_invalid",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="LLM Tool selection returned no valid Tool names",
                    safe_to_resume=True,
                    metadata={"plugin_id": self.plugin_id},
                )
            )
        self._selected_by_run[context.run_id] = names
        self._prepared_strategy_by_run[context.run_id] = "llm"

    def select(self, request: ToolSelectionRequest) -> ToolSelectionResult:
        self._remember_catalog(request.run_id, request.tools)
        prepared = self._selected_by_run.get(request.run_id)
        strategy = self._prepared_strategy_by_run.get(request.run_id)
        if prepared is None:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="tool_selection.not_prepared",
                    category=ErrorCategory.INTERNAL,
                    message="LLM Tool selection was used before prepare completed",
                    safe_to_resume=True,
                    metadata={"plugin_id": self.plugin_id},
                )
            )
        preferred = tuple(
            dict.fromkeys((*_recent_tool_names(request.messages), *prepared))
        )
        selected = self._bounded(request, preferred)
        return self._result(request, selected, strategy or "llm")

    def release_run(self, run_id: str) -> None:
        super().release_run(run_id)
        self._selected_by_run.pop(run_id, None)
        self._prepared_strategy_by_run.pop(run_id, None)
