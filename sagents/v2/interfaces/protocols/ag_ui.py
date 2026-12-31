"""Project Native RuntimeEvents into AG-UI plus optional Sage extensions."""

from __future__ import annotations

import json

from sagents.v2.contracts.events import (
    ArtifactEventData,
    FlowEventData,
    InteractionEventData,
    ItemEventData,
    JobEventData,
    PolicyEventData,
    ProtocolEventData,
    RunEventData,
    RuntimeEvent,
    SandboxEventData,
    SessionCommitEventData,
    SteeringEventData,
    ToolEventData,
    UsageEventData,
    StepEventData,
)
from sagents.v2.contracts.items import (
    ActivityItemData,
    ErrorItemData,
    JsonBlock,
    MessageItemData,
    ReasoningItemData,
    TextBlock,
    ToolCallItemData,
    ToolResultItemData,
    Visibility,
)
from sagents.v2.interfaces.protocols.contracts import (
    AdapterCapabilities,
    AdapterResult,
    MappingFidelity,
    frame,
    loss,
)


class AgUiProtocolAdapter:
    """AG-UI event adapter with explicit Sage extensions for kernel-only facts."""

    plugin_id = "sage.protocol.ag-ui"
    name = "AG-UI protocol adapter"
    description = "Projects Sage events into AG-UI frames."
    protocol = "ag-ui"
    version = "0.1"

    def __init__(self, *, enable_sage_extensions: bool = True) -> None:
        self.enable_sage_extensions = enable_sage_extensions
        self._started_text: dict[str, str] = {}
        self._started_reasoning: dict[str, str] = {}
        self._streamed_text: set[str] = set()
        self._streamed_reasoning: set[str] = set()
        self._hidden_items: set[str] = set()

    async def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            protocol=self.protocol,
            protocol_version=self.version,
            adapter_version="sage-v2/1",
            supports_run_lifecycle=True,
            supports_item_lifecycle=True,
            supports_reasoning=True,
            supports_tool_lifecycle=True,
            supports_interactions=self.enable_sage_extensions,
            supports_pause_resume=self.enable_sage_extensions,
            supports_exact_cursor_replay=False,
            supports_flow=self.enable_sage_extensions,
            supports_artifacts=True,
            extensions=("sage-native-events",) if self.enable_sage_extensions else (),
        )

    def translate(self, event: RuntimeEvent) -> AdapterResult:
        result = self._translate(event)
        if event.type not in {"step.started", "run.completed"}:
            return result
        # Model steps in one Run are sequential. A worker can die after a
        # durable start, leaving only ephemeral deltas and no Item snapshot.
        # Close those frames at the next durable boundary, even on replay.
        frames = []
        for started, streamed, ends in (
            (self._started_text, self._streamed_text, ("TEXT_MESSAGE_END",)),
            (self._started_reasoning, self._streamed_reasoning, ("REASONING_MESSAGE_END", "REASONING_END")),
        ):
            for item_id, run_id in tuple(started.items()):
                if run_id != event.run_id:
                    continue
                del started[item_id]
                streamed.discard(item_id)
                frames.extend(self._frame(event, name, {"messageId": item_id}) for name in ends)
                frames.extend(self._extension(event, "sage.message.interrupted", {
                    "message_id": item_id, "status": "cancelled",
                }).frames)
        if not frames:
            return result
        return AdapterResult(frames=(*frames, *result.frames), losses=result.losses)

    def _translate(self, event: RuntimeEvent) -> AdapterResult:
        data = event.data
        if isinstance(data, RunEventData):
            return self._run(event, data)
        if isinstance(data, ItemEventData):
            return self._item(event, data)
        if isinstance(data, ToolEventData):
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "CUSTOM",
                        {"name": event.type, "value": data.model_dump(mode="json")},
                    ),
                ),
                losses=(
                    loss(
                        event,
                        fidelity=MappingFidelity.EXTENSION,
                        code="ag_ui.tool_state_extension",
                        detail="AG-UI tool item events do not cover Sage dispatch/reconcile states",
                        preserved_by_extension=True,
                    ),
                ),
            )
        if isinstance(data, ArtifactEventData):
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "ACTIVITY_SNAPSHOT",
                        {
                            "messageId": data.artifact.artifact_id,
                            "activityType": "artifact",
                            "content": data.model_dump(mode="json"),
                            "replace": True,
                        },
                    ),
                )
            )
        if isinstance(data, UsageEventData):
            return self._extension(event, "sage.usage", data.model_dump(mode="json"))
        if (
            isinstance(
                data,
                (
                    InteractionEventData,
                    FlowEventData,
                    SandboxEventData,
                    PolicyEventData,
                    SteeringEventData,
                    JobEventData,
                    ProtocolEventData,
                    SessionCommitEventData,
                    StepEventData,
                ),
            )
            or event.type == "checkpoint.committed"
        ):
            return self._extension(
                event, f"sage.{event.type}", data.model_dump(mode="json")
            )
        return self._unsupported(event, "AG-UI has no mapping for this event family")

    def _run(self, event, data):
        if event.type == "run.started":
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "RUN_STARTED",
                        {"threadId": event.session_id, "runId": event.run_id},
                    ),
                )
            )
        if event.type == "run.completed":
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "RUN_FINISHED",
                        {"threadId": event.session_id, "runId": event.run_id},
                    ),
                )
            )
        if event.type == "run.failed":
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "RUN_ERROR",
                        {
                            "message": data.error.message
                            if data.error
                            else "run failed",
                            "code": data.error.code if data.error else None,
                            "details": data.error.metadata if data.error else {},
                        },
                    ),
                )
            )
        if event.type == "run.cancelled":
            return self._extension(
                event, "sage.run.cancelled", data.model_dump(mode="json")
            )
        if event.type in {
            "run.suspended",
            "run.resume_requested",
            "run.resumed",
            "run.pause_requested",
        }:
            return self._extension(
                event, f"sage.{event.type}", data.model_dump(mode="json")
            )
        return self._extension(
            event, f"sage.{event.type}", data.model_dump(mode="json")
        )

    def _item(self, event, data):
        """Maintain AG-UI start/content/end framing for one canonical Item."""

        item_id = event.item_id or (data.item.item_id if data.item else event.event_id)
        visibility = data.item.visibility if data.item is not None else data.visibility
        if visibility is not None and visibility != Visibility.PUBLIC:
            self._hidden_items.add(item_id)
        if item_id in self._hidden_items:
            # Do not fall back to a CUSTOM frame: it would expose the same
            # private content through Sage extensions during live or replay.
            return AdapterResult(losses=(loss(
                event,
                fidelity=MappingFidelity.LOSSY,
                code="ag_ui.non_public_item",
                detail="Non-public Item omitted from the user-facing projection",
            ),))
        if event.type == "message.started":
            if item_id in self._started_text:
                return self._extension(
                    event, f"sage.{event.type}", data.model_dump(mode="json")
                )
            self._started_text[item_id] = event.run_id
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "TEXT_MESSAGE_START",
                        {"messageId": item_id, "role": "assistant"},
                    ),
                )
            )
        if event.type == "reasoning.started":
            if item_id in self._started_reasoning:
                return self._extension(
                    event, f"sage.{event.type}", data.model_dump(mode="json")
                )
            self._started_reasoning[item_id] = event.run_id
            return AdapterResult(
                frames=(
                    self._frame(event, "REASONING_START", {"messageId": item_id}),
                    self._frame(
                        event,
                        "REASONING_MESSAGE_START",
                        {"messageId": item_id, "role": "reasoning"},
                    ),
                )
            )
        if event.type == "message.delta":
            self._streamed_text.add(item_id)
            frames = []
            if item_id not in self._started_text:
                self._started_text[item_id] = event.run_id
                frames.append(
                    self._frame(
                        event,
                        "TEXT_MESSAGE_START",
                        {"messageId": item_id, "role": "assistant"},
                    )
                )
            frames.append(
                self._frame(
                    event,
                    "TEXT_MESSAGE_CONTENT",
                    {"messageId": item_id, "delta": data.delta},
                )
            )
            return AdapterResult(frames=tuple(frames))
        if event.type == "reasoning.delta":
            self._streamed_reasoning.add(item_id)
            frames = []
            if item_id not in self._started_reasoning:
                self._started_reasoning[item_id] = event.run_id
                frames.extend(
                    (
                        self._frame(event, "REASONING_START", {"messageId": item_id}),
                        self._frame(
                            event,
                            "REASONING_MESSAGE_START",
                            {"messageId": item_id, "role": "reasoning"},
                        ),
                    )
                )
            frames.append(
                self._frame(
                    event,
                    "REASONING_MESSAGE_CONTENT",
                    {"messageId": item_id, "delta": data.delta},
                )
            )
            return AdapterResult(frames=tuple(frames))
        if data.item is None:
            return self._extension(
                event, f"sage.{event.type}", data.model_dump(mode="json")
            )
        item = data.item.data
        if isinstance(item, MessageItemData):
            text = self._text(item.content)
            frames = []
            if item_id not in self._started_text:
                frames.append(
                    self._frame(
                        event,
                        "TEXT_MESSAGE_START",
                        {"messageId": item_id, "role": item.role},
                    )
                )
            if item_id not in self._streamed_text:
                frames.append(
                    self._frame(
                        event,
                        "TEXT_MESSAGE_CONTENT",
                        {"messageId": item_id, "delta": text},
                    )
                )
            frames.append(
                self._frame(event, "TEXT_MESSAGE_END", {"messageId": item_id})
            )
            self._started_text.pop(item_id, None)
            self._streamed_text.discard(item_id)
            if data.item.status.value in {"cancelled", "suspended", "failed"}:
                frames.extend(self._extension(event, "sage.message.interrupted", {
                    "message_id": item_id, "status": data.item.status.value,
                }).frames)
            return AdapterResult(frames=tuple(frames))
        if isinstance(item, ReasoningItemData):
            text = self._text(item.content)
            frames = []
            if item_id not in self._started_reasoning:
                frames.extend(
                    (
                        self._frame(event, "REASONING_START", {"messageId": item_id}),
                        self._frame(
                            event,
                            "REASONING_MESSAGE_START",
                            {"messageId": item_id, "role": "reasoning"},
                        ),
                    )
                )
            if item_id not in self._streamed_reasoning:
                frames.append(
                    self._frame(
                        event,
                        "REASONING_MESSAGE_CONTENT",
                        {"messageId": item_id, "delta": text},
                    )
                )
            frames.extend(
                (
                    self._frame(event, "REASONING_MESSAGE_END", {"messageId": item_id}),
                    self._frame(event, "REASONING_END", {"messageId": item_id}),
                )
            )
            self._started_reasoning.pop(item_id, None)
            self._streamed_reasoning.discard(item_id)
            if data.item.status.value in {"cancelled", "suspended", "failed"}:
                frames.extend(self._extension(event, "sage.message.interrupted", {
                    "message_id": item_id, "status": data.item.status.value,
                }).frames)
            return AdapterResult(frames=tuple(frames))
        if isinstance(item, ToolCallItemData):
            arguments = item.arguments_json or json.dumps(
                item.arguments or {}, separators=(",", ":")
            )
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "TOOL_CALL_START",
                        {
                            "toolCallId": item.tool_call_id,
                            "toolCallName": item.tool_name,
                            "parentMessageId": item_id,
                        },
                    ),
                    self._frame(
                        event,
                        "TOOL_CALL_ARGS",
                        {"toolCallId": item.tool_call_id, "delta": arguments},
                    ),
                    self._frame(
                        event, "TOOL_CALL_END", {"toolCallId": item.tool_call_id}
                    ),
                )
            )
        if isinstance(item, ToolResultItemData):
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "TOOL_CALL_RESULT",
                        {
                            "messageId": item_id,
                            "toolCallId": item.tool_call_id,
                            "content": self._tool_result_text(item.content),
                            "role": "tool",
                        },
                    ),
                )
            )
        if isinstance(item, ActivityItemData):
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "ACTIVITY_SNAPSHOT",
                        {
                            "messageId": item_id,
                            "activityType": item.activity_type,
                            "content": item.state,
                            "replace": True,
                        },
                    ),
                )
            )
        if isinstance(item, ErrorItemData):
            return AdapterResult(
                frames=(
                    self._frame(
                        event,
                        "RUN_ERROR",
                        {"message": item.error.message, "code": item.error.code, "details": item.error.metadata},
                    ),
                )
            )
        return self._extension(
            event, f"sage.item.{item.kind}", data.model_dump(mode="json")
        )

    def _extension(self, event, name, value):
        if not self.enable_sage_extensions:
            return self._unsupported(
                event, f"{event.type} requires Sage AG-UI extension"
            )
        return AdapterResult(
            frames=(self._frame(event, "CUSTOM", {"name": name, "value": value}),),
            losses=(
                loss(
                    event,
                    fidelity=MappingFidelity.EXTENSION,
                    code="ag_ui.sage_extension",
                    detail="fact is preserved in a namespaced Sage custom event",
                    preserved_by_extension=True,
                ),
            ),
        )

    def _unsupported(self, event, detail):
        return AdapterResult(
            losses=(
                loss(
                    event,
                    fidelity=MappingFidelity.UNSUPPORTED,
                    code="ag_ui.unsupported",
                    detail=detail,
                ),
            )
        )

    def _frame(self, event, name, payload):
        if name == "TEXT_MESSAGE_START":
            payload = {**payload, "timestamp": int(event.occurred_at.timestamp() * 1000)}
            if payload["role"] == "assistant":
                # Keep the native Run identity across AG-UI stream resumptions.
                payload["rawEvent"] = {"run_id": event.run_id}
        return frame(
            event,
            protocol=self.protocol,
            version=self.version,
            name=name,
            payload=payload,
        )

    @staticmethod
    def _tool_result_text(blocks):
        # AG-UI tool results carry structured data as JSON-encoded text.
        return "\n".join(
            block.text
            if isinstance(block, TextBlock)
            else json.dumps(block.value, ensure_ascii=False)
            for block in blocks
            if isinstance(block, (TextBlock, JsonBlock))
        )

    @staticmethod
    def _text(blocks):
        return "\n".join(block.text for block in blocks if isinstance(block, TextBlock))
