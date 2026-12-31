"""Provider-request construction for one Agent loop step.

The loop controls durable ordering and side-effect barriers. This module owns
the replaceable projection from canonical loop state to one model request.
"""

from __future__ import annotations

from sagents.v2.prompt_i18n import prompt_text, run_prompt_language
import json
from dataclasses import dataclass
from typing import Any, Protocol

from sagents.v2.context import ContextAssembler, DefaultContextAssembler
from sagents.v2.context.contracts import ContextBudget
from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.run_state import RunSnapshot
from sagents.v2.i18n import tr
from sagents.v2.model.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelToolDefinition,
)
from sagents.v2.model.provider import ModelProvider
from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.localization import localize_tool_definition
from sagents.v2.tool.provider import ToolCatalog
from sagents.v2.tool.selection import (
    ToolSearchPolicy, ToolSelectionPolicy, ToolSelectionRequest, ToolSelectionResult,
)
from sagents.v2.contracts.common import new_id


@dataclass(frozen=True)
class PreparedAgentStep:
    """Model request and the exact Tool definitions visible to its policy."""

    request: ModelRequest
    tools: tuple[ToolDefinition, ...]


class AgentStepRequestBuilder(Protocol):
    """Port for constructing one provider-facing Agent step request."""

    async def prepare(
        self,
        *,
        command: StartRun,
        run_id: str,
        turn_id: str,
        step_id: str,
        messages: tuple[ModelMessage, ...],
        pending_continuation_reason: str | None,
        language: str | None,
    ) -> PreparedAgentStep: ...


class DefaultAgentStepRequestBuilder:
    """Default context assembly, Tool projection, and request construction."""

    def __init__(
        self,
        *,
        context_assembler: ContextAssembler,
        tool_catalog: ToolCatalog,
        tool_selection_policy: ToolSelectionPolicy,
        direct_tools: tuple[str, ...] = (),
        context_budget: ContextBudget | None = None,
        model: ModelProvider | None = None,
    ) -> None:
        self.context_assembler = context_assembler
        self._reuse_run_snapshot = type(context_assembler) is DefaultContextAssembler
        self.tool_catalog = tool_catalog
        self.tool_selection_policy = tool_selection_policy
        self.direct_tools = direct_tools
        self.context_budget = context_budget
        self.model = model

    async def prepare(
        self,
        *,
        command: StartRun,
        run_id: str,
        turn_id: str,
        step_id: str,
        messages: tuple[ModelMessage, ...],
        pending_continuation_reason: str | None,
        language: str | None,
        run_snapshot: RunSnapshot | None = None,
        text_only: bool = False,
    ) -> PreparedAgentStep:
        model_binding = command.config.model_bindings.get("primary", "primary")
        capabilities = await media_capabilities(self.model, model_binding)
        search_policy = not text_only and isinstance(self.tool_selection_policy, ToolSearchPolicy)
        if text_only:
            catalog_tools = ()
            # A terminal Goal reply has no executable tools or hidden tool index.
            # Keep request-budget and tool-selection diagnostics consistent.
            selection = ToolSelectionResult(
                tools=(), strategy="text_only", catalog_count=0,
                selected_count=0, schema_characters=0,
            )
        else:
            catalog_tools = await self.tool_catalog.list_tools(run_id=run_id)
            catalog_tools = tools_for_invocation_mode(
                catalog_tools, command.invocation_mode
            )
            catalog_tools = filter_media_tools(catalog_tools, capabilities)
            window = getattr(self.context_assembler, "windowed_ledger", None)
            selection = self.tool_selection_policy.select(
                ToolSelectionRequest(
                    run_id=run_id,
                    tools=catalog_tools,
                    direct_tools=self.direct_tools,
                    messages=(
                        await window(command, messages, run_id=run_id)
                        if window and not search_policy else messages
                    ),
                )
            )
        response_language = str(
            command.config.metadata.get("response_language") or language or "en"
        )
        request_tools = _model_tool_definitions(selection.tools, response_language)
        # The index advertises policy-authorized deferred tools by name even
        # when their schemas are omitted. Preserve that distinction on replay.
        indexed_names = {name for name, _ in selection.hidden_tool_index}
        indexed_deferred = tuple(
            t.name for t in catalog_tools if t.defer_loading and t.name in indexed_names
        )
        hidden_index_messages = (
            (self._tool_index_message(selection.hidden_tool_index, language),)
            if selection.hidden_tool_index
            else ()
        )
        continuation_messages = (
            (
                self._continuation_message(
                    pending_continuation_reason,
                    run_prompt_language(command.config.metadata),
                ),
            )
            if pending_continuation_reason
            else ()
        )
        suffix_messages = (*hidden_index_messages, *continuation_messages)
        options: dict[str, Any] = {"run_id": run_id}
        if self._reuse_run_snapshot and run_snapshot is not None:
            options["run_snapshot"] = run_snapshot
        if isinstance(self.context_assembler, DefaultContextAssembler):
            options["media_capabilities"] = capabilities
        prepared_messages = await self.context_assembler.prepare_messages(command, messages, **options)
        prepared_messages = (*prepared_messages, *suffix_messages)
        if search_policy:
            selection = self.tool_selection_policy.select_for_context(
                ToolSelectionRequest(
                    run_id=run_id, tools=catalog_tools, messages=prepared_messages,
                    direct_tools=self.direct_tools,
                )
            )
            request_tools = _model_tool_definitions(selection.tools, response_language)
        request = ModelRequest(
            request_id=new_id("model_request"),
            run_id=run_id,
            model_binding=model_binding,
            messages=prepared_messages,
            tools=request_tools,
            max_output_tokens=(
                command.config.max_output_tokens
                or command.config.metadata.get("max_output_tokens")
            ),
            tool_choice="auto" if selection.tools else None,
            metadata={
                "turn_id": turn_id,
                "step_id": step_id,
                "request_budget": {
                    "context_budget": self.context_budget.model_dump(mode="json")
                    if self.context_budget
                    else None,
                    "canonical_message_count": len(messages),
                    "projected_message_count": len(prepared_messages),
                    # Exact, not a token estimate: lets hosts watch Skill and
                    # role prompt growth without a local tokenizer.
                    "system_characters": sum(
                        len(getattr(block, "text", ""))
                        for message in prepared_messages
                        if message.role in {"system", "developer"}
                        for block in message.content
                    ),
                    "accounting_method": "provider_reported",
                },
                "tool_selection": {
                    "plugin": self.tool_selection_policy.plugin_id,
                    "strategy": selection.strategy,
                    "catalog_count": selection.catalog_count,
                    "selected_count": selection.selected_count,
                    "schema_characters": selection.schema_characters,
                    "hidden_index_count": len(selection.hidden_tool_index),
                    **({"indexed_deferred": indexed_deferred} if indexed_deferred else {}),
                    "index_characters": selection.index_characters,
                    "expanded_tools": selection.expanded_tools,
                },
            },
        )
        return PreparedAgentStep(request=request, tools=selection.tools)

    def observe_response(self, request: ModelRequest, response: ModelResponse) -> None:
        """Schedule compression from actual provider usage, never an estimate."""
        if response.usage.reported:
            observer = getattr(self.context_assembler, "observe_usage", None)
            if observer is not None:
                observer(request.run_id, response.usage.input_tokens)

    @staticmethod
    def _tool_index_message(
        hidden_tool_index: tuple[tuple[str, str], ...], language: str | None
    ) -> ModelMessage:
        tool_index = json.dumps(
            [
                {"name": name, "description": description}
                for name, description in hidden_tool_index
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return ModelMessage(
            role="developer",
            content=(
                TextBlock(
                    text=(
                        "<available_tool_index>\n"
                        f"{tr('tool_selection.index_instruction', language)}\n"
                        f"{tool_index}\n"
                        "</available_tool_index>"
                    )
                ),
            ),
            metadata={
                "inference_view_only": True,
                "runtime_tool_index": True,
                "context_protected": True,
            },
        )

    @staticmethod
    def _continuation_message(reason: str, language: str | None = None) -> ModelMessage:
        return ModelMessage(
            role="user",
            content=(
                TextBlock(
                    text=(
                        "<runtime_continuation_guidance>\n"
                        f"{prompt_text('continuation', language, reason=reason)}\n"
                        "</runtime_continuation_guidance>"
                    )
                ),
            ),
            metadata={
                "inference_view_only": True,
                "runtime_continuation_guidance": True,
                "context_protected": True,
            },
        )


def tools_for_invocation_mode(
    tools: tuple[ToolDefinition, ...], invocation_mode: str | None
) -> tuple[ToolDefinition, ...]:
    """Apply the same mode gate during Run preparation and every model step."""

    visible_mode_tools = {
        "plan": {"goal_submit"},
        "goal": {"goal_submit", "goal_update"},
    }.get(invocation_mode, set()) if invocation_mode is not None else set()
    mode_tools = {"goal_submit", "goal_update"}
    return tuple(
        tool
        for tool in tools
        if tool.name not in mode_tools or tool.name in visible_mode_tools
    )


async def media_capabilities(
    model: ModelProvider | None, model_binding: str
) -> ModelCapabilities | None:
    if model is None:
        return None
    try:
        return await model.capabilities(model_binding)
    except Exception:
        # Continue serving text when capability discovery is unavailable.
        return ModelCapabilities(
            supports_streaming=True,
            supports_tools=False,
            supports_parallel_tool_calls=False,
            supports_reasoning=False,
            supports_multimodal_input=False,
            supports_structured_output=False,
        )


def filter_media_tools(
    tools: tuple[ToolDefinition, ...], capabilities: ModelCapabilities | None
) -> tuple[ToolDefinition, ...]:
    if capabilities is None:
        return tools
    accepted = {
        kind
        for kind, supported in (
            ("audio", capabilities.supports_audio_input),
            ("video", capabilities.supports_video_input),
        )
        if supported is True
    }
    return tuple(
        tool for tool in tools if accepted.issuperset(tool.required_model_inputs)
    )


async def tools_for_model_inputs(
    tools: tuple[ToolDefinition, ...],
    model: ModelProvider | None,
    model_binding: str,
) -> tuple[ToolDefinition, ...]:
    if not any(tool.required_model_inputs for tool in tools):
        return tools
    return filter_media_tools(tools, await media_capabilities(model, model_binding))


__all__ = [
    "AgentStepRequestBuilder",
    "DefaultAgentStepRequestBuilder",
    "PreparedAgentStep",
    "tools_for_invocation_mode",
    "tools_for_model_inputs",
]


def _model_tool_definitions(tools, language):
    return tuple(
        ModelToolDefinition(
            name=localized.name,
            description=localized.description,
            input_schema=localized.input_schema,
            strict=localized.strict,
            output_schema=localized.output_schema,
        )
        for tool in tools
        for localized in (localize_tool_definition(tool, language),)
    )
