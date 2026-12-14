"""OpenAI Responses API adapter for the v2 model capability port."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal

from openai import AsyncOpenAI
from pydantic import Field

from sagents.v2.contracts.common import StrictModel, new_id
from sagents.v2.contracts.conversation import is_tool_context, is_user_request
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.items import (
    FileBlock,
    ImageBlock,
    JsonBlock,
    ResourceRefBlock,
    TextBlock,
    UsageSummary,
)
from sagents.v2.contracts.provider_state import make_provider_state, read_provider_state
from sagents.v2.model.contracts import (
    ModelCapabilities,
    ModelEventKind,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
)
from sagents.v2.model.failures import (
    annotate_error,
    annotate_stream_failure,
    failure_from_error,
)
from sagents.v2.model.media_evidence import media_evidence, media_history_text
from sagents.v2.model.plugins._shared.image_limits import (
    OPENAI_INLINE_IMAGE_BYTES,
    OPENAI_INLINE_IMAGE_EDGE,
    OPENAI_MAX_IMAGES,
    OPENAI_MAX_REQUEST_BYTES,
    limit_openai_images,
    openai_request_bytes,
    openai_request_limit,
    request_too_large,
    retry_openai_image_payload,
)
from sagents.v2.model.plugins._shared.media import (
    media_kind,
    omitted_media_text,
    resolve_media_capabilities,
)
from sagents.v2.model.plugins._shared.responses_media import ResponsesMedia
from sagents.v2.model.plugins._shared.responses_video import (
    DEFAULT_FRAME_BYTES,
    DEFAULT_MAX_FRAMES,
)
from sagents.v2.model.plugins._shared.stream_idle import StreamIdleTimeout
from sagents.v2.model.plugins._shared.usage import canonical_token_usage
from sagents.v2.model.plugins._shared.video_storage import current_turn_start
from sagents.v2.model.plugins._shared.wire import (
    ProviderStreamFailure,
    compact_json,
    minimum_reasoning_control,
    parse_tool_arguments,
    provider_error,
    stream_incomplete_error,
    validate_extra_body,
    wire_json_value,
    wire_value,
)
from sagents.v2.model.wire_diagnostics import record_wire_event, record_wire_request
from sagents.v2.runtime.credentials.contracts import CredentialMaterial

_HOST_OWNED_REQUEST_FIELDS = frozenset(
    {
        "model",
        "input",
        "stream",
        "store",
        "tools",
        "tool_choice",
        "max_output_tokens",
        "temperature",
        "top_p",
        "reasoning",
        "include",
        "text",
    }
)


class OpenAIResponsesConfig(StrictModel):
    """Configuration that is safe to persist because credentials live elsewhere."""

    provider_id: str = "openai-responses"
    base_url: str = "https://api.openai.com/v1"
    model: str
    capabilities: ModelCapabilities
    default_max_output_tokens: int | None = Field(default=None, gt=0)
    default_temperature: float | None = None
    default_top_p: float | None = None
    reasoning_effort: str | None = None
    invocation_strategy: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=120, gt=0)
    stream_idle_timeout_seconds: float | None = Field(
        default=None, gt=0, allow_inf_nan=False
    )
    max_request_bytes: int | None = Field(default=None, gt=0, le=OPENAI_MAX_REQUEST_BYTES)
    max_inline_images: int = Field(default=OPENAI_MAX_IMAGES, ge=0, le=OPENAI_MAX_IMAGES)
    max_inline_image_bytes: int = Field(default=OPENAI_INLINE_IMAGE_BYTES, gt=0, le=OPENAI_MAX_REQUEST_BYTES)
    max_inline_image_edge: int = Field(default=OPENAI_INLINE_IMAGE_EDGE, gt=0, le=65_535)
    store: bool = False
    managed_sessions_at_tail: bool = True
    video_execution: Literal["client", "server"] = "server"
    max_video_rounds: int = Field(default=8, ge=1, le=32)
    max_video_frames: int = Field(default=DEFAULT_MAX_FRAMES, ge=1, le=16384)
    max_video_frame_bytes: int = Field(default=DEFAULT_FRAME_BYTES, gt=0, le=OPENAI_MAX_REQUEST_BYTES)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    reasoning_parameter_fallback: bool = False


class OpenAIResponsesModelProvider:
    """Map v2 messages, tools, and stream events to the Responses API.

    The adapter is stateless by default (`store=False`) because the Sage Run
    ledger is authoritative.  Hosts may opt into provider storage explicitly,
    but this adapter never relies on `previous_response_id` for correctness.
    """

    plugin_id = "sage.model.openai-responses"
    plugin_version = "3.0.0"
    name = "OpenAI Responses"
    description = "Uses typed input/output items and Responses streaming events."

    @classmethod
    def apply_capability_profile(cls, config, profile):
        """Apply only a Responses-owned persisted invocation strategy."""

        strategy = profile.invocation_strategy
        reasoning_effort = config.reasoning_effort
        if (
            reasoning_effort is None
            and strategy.get("reasoning_disable_strategy") == "reasoning_effort_none"
        ):
            reasoning_effort = "none"
        return config.model_copy(
            update={
                "invocation_strategy": dict(profile.invocation_strategy),
                "default_max_output_tokens": min(
                    config.default_max_output_tokens
                    or profile.effective_max_output_tokens,
                    profile.effective_max_output_tokens,
                ),
                "reasoning_effort": reasoning_effort,
            }
        )

    def __init__(
        self,
        config: OpenAIResponsesConfig,
        credential: CredentialMaterial | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        if client is None and credential is None:
            raise ValueError("credential is required when client is not injected")
        self.config = config
        self._owns_client = client is None
        if client is not None:
            self._client = client
            if isinstance(getattr(client, "max_retries", None), int) and client.max_retries:
                import warnings
                warnings.warn("Injected model clients must disable SDK retries (max_retries=0)", RuntimeWarning, stacklevel=2)
        else:
            assert credential is not None
            self._client = AsyncOpenAI(
                api_key=credential.secret.get_secret_value(),
                base_url=config.base_url,
                timeout=config.timeout_seconds,
                max_retries=0,
            )
        self._reasoning_control_rejected = False

    @property
    def raw_client(self) -> Any:
        return self._client

    async def close(self) -> None:
        """Release only the SDK client created by this plugin instance."""

        if not self._owns_client:
            return
        close = getattr(self._client, "close", None) or getattr(
            self._client, "aclose", None
        )
        if close is None:
            return
        result = close()
        if hasattr(result, "__await__"):
            await result

    async def capabilities(self, model_binding: str) -> ModelCapabilities:
        capabilities = resolve_media_capabilities(
            self.config.capabilities, native=True, default=False
        )
        if not (capabilities.supports_video_input or capabilities.supports_audio_input):
            return capabilities
        return capabilities.model_copy(update={
            "supports_remote_audio_input": False,
            "media_request_bytes": openai_request_limit(self.config),
            "hosts_inline_video": capabilities.supports_video_input is True,
            "supports_workspace_video": (
                capabilities.supports_video_input is True and self.config.video_execution == "client"
            ),
        })

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        return self._stream(request)

    async def probe_capabilities(self, request):
        """Probe only the Responses wire contract owned by this plugin."""

        from sagents.v2.model.capability_probe import (
            capability_probe_config,
            model_capability_profile,
            negotiate_model_output_limit,
            probe_model_capabilities,
            probe_model_reasoning_controls,
        )

        probe_config = capability_probe_config(self.config)
        effective, _ = await negotiate_model_output_limit(self, request)

        def clone(
            *,
            reasoning_effort: str | None = None,
            extra_body: dict[str, Any] | None = None,
        ):
            config = probe_config.model_copy(
                update={
                    "default_max_output_tokens": effective,
                    "reasoning_effort": reasoning_effort,
                    "extra_body": dict(extra_body or {}),
                }
            )
            return self.__class__(config, client=self.raw_client)

        model_provider = clone()
        report = await probe_model_capabilities(
            model_provider,
            media_inputs=(
                ("audio_input", "video_input")
                if self.config.video_execution == "client"
                else ("audio_input",)
            ),
            hosted_video=self.config.video_execution == "server",
            model_binding=request.model_binding,
            max_output_tokens=effective,
            timeout_seconds=request.timeout_seconds,
        )

        def reasoning_provider(strategy: str, effort: str | None):
            if effort is not None:
                return clone(reasoning_effort=effort)
            if strategy == "reasoning_effort_none":
                return clone(reasoning_effort="none")
            return clone()

        reasoning, reasoning_metadata = await probe_model_reasoning_controls(
            base_provider=model_provider,
            provider_factory=reasoning_provider,
            report=report,
            request=request,
            max_output_tokens=effective,
            disable_strategies=("omit", "reasoning_effort_none"),
            effort_strategies=("reasoning_effort",),
        )
        return model_capability_profile(
            plugin_id=self.plugin_id,
            plugin_version=self.plugin_version,
            protocol="openai-responses",
            request=request,
            effective_max_output_tokens=effective,
            report=report,
            reasoning=reasoning,
            invocation_strategy={
                "reasoning_disable_strategy": reasoning_metadata["disable_strategy"],
                "reasoning_behavior": reasoning_metadata["behavior"],
                "reasoning_effort_strategy": reasoning_metadata["effort_strategy"],
                "supported_reasoning_efforts": reasoning_metadata["supported_efforts"],
                "text_only_reasoning_efforts": reasoning_metadata["text_only_efforts"],
                "unsupported_reasoning_efforts": reasoning_metadata[
                    "unsupported_efforts"
                ],
                "supports_json_object": report.supports_json_object,
                "auxiliary_json_compatible": bool(
                    reasoning_metadata["auxiliary_json"].get("status") == "supported"
                ),
            },
        )

    def diagnostic_request(self, request: ModelRequest) -> dict[str, Any]:
        """Preview SDK arguments without uploading files. Video IDs are placeholders."""
        payload, _, _ = self._prepare_request(request)
        return payload

    def _prepare_request(
        self, request: ModelRequest,
    ) -> tuple[dict[str, Any], ResponsesMedia, bool]:
        self._validate_request(request)
        media = ResponsesMedia(
            self.config.capabilities, tools_disabled=request.tool_choice == "none",
            execution=self.config.video_execution, run_id=request.run_id,
            retry=request.metadata.get("video_read_retry", 0),
            max_frames=self.config.max_video_frames,
            frame_bytes=min(self.config.max_video_frame_bytes, openai_request_limit(self.config)),
        )
        messages, has_session_tail = (
            self._move_managed_sessions(request.messages)
            if self.config.managed_sessions_at_tail
            else (request.messages, False)
        )
        payload: dict[str, Any] = {
            "model": self.config.model,
            "input": self._input_items(messages, media),
            "stream": True,
            "store": self.config.store,
        }
        if request.tools or media.pending:
            payload["tools"] = [self._tool_definition(tool) for tool in request.tools]
            if media.pending:
                payload["tools"].append({"type": "video_read", "execution": media.execution})
                if media.execution == "client":
                    payload.update(
                        instructions=media.guidance(self.config.max_video_rounds),
                        store=False,
                        parallel_tool_calls=False,
                        include=["reasoning.encrypted_content"],
                    )
            if request.tool_choice is not None:
                payload["tool_choice"] = request.tool_choice
        maximum = request.max_output_tokens or self.config.default_max_output_tokens
        if maximum is not None:
            payload["max_output_tokens"] = maximum
        temperature = (
            request.temperature
            if request.temperature is not None
            else self.config.default_temperature
        )
        if temperature is not None:
            payload["temperature"] = temperature
        if self.config.default_top_p is not None:
            payload["top_p"] = self.config.default_top_p
        effort = self.config.reasoning_effort
        if request.reasoning_mode == "minimum":
            control, effort = minimum_reasoning_control(
                self.config.invocation_strategy, default_disable="reasoning_effort_none"
            )
            if control == "reasoning_effort_none":
                effort = "none"
        if effort is not None and not self._reasoning_control_rejected:
            payload["reasoning"] = {"effort": effort}
            if not self.config.store:
                payload["include"] = ["reasoning.encrypted_content"]
        if request.response_format == "json_object":
            payload["text"] = {"format": {"type": "json_object"}}
        elif request.response_schema is not None:
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "sage_response",
                    "strict": True,
                    "schema": request.response_schema,
                }
            }
        validate_extra_body(
            self.config.extra_body,
            reserved_fields=_HOST_OWNED_REQUEST_FIELDS,
            provider=self.config.provider_id,
        )
        if media.pending and media.execution == "client":
            validate_extra_body(
                self.config.extra_body,
                reserved_fields=frozenset({"previous_response_id", "conversation", "parallel_tool_calls"}),
                provider=self.config.provider_id,
            )
        if self.config.extra_body:
            extra_body = dict(self.config.extra_body)
            if media.pending and media.execution == "client":
                instructions = extra_body.pop("instructions", None)
                if instructions:
                    payload["instructions"] = f"{instructions}\n\n{payload['instructions']}"
            if extra_body:
                payload["extra_body"] = extra_body
        return payload, media, has_session_tail

    async def _stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        payload, media, has_session_tail = self._prepare_request(request)
        original_sources = {}
        request_bytes = 0
        upstream = None
        response_id = None
        text = ""
        refused = False
        reasoning = ""
        finish_reason = "completed"
        usage = UsageSummary(models=(self.config.model,))
        tool_fragments: dict[str, dict[str, str]] = {}
        reasoning_items: dict[str, dict[str, Any]] = {}
        streamed_reasoning_ids: set[str] = set()
        unattributed_reasoning = False
        terminal_event_received = False
        idle = StreamIdleTimeout(
            self.config.stream_idle_timeout_seconds, provider=self.config.provider_id
        )

        compatibility_fallback: dict[str, Any] | None = None
        def stream_failure(error):
            if media.sent_segment:
                failure = failure_from_error(error)
                error = annotate_error(error, failure.model_copy(update={"phase": "video_read"}))
            observed_usage = usage
            return SageV2Error(annotate_stream_failure(
                error.model_copy(update={"metadata": {
                    **error.metadata, "request_bytes": request_bytes,
                }}), provider=self.config.provider_id, usage=observed_usage,
                response_id=response_id, terminal_received=terminal_event_received,
                text=text, reasoning=reasoning, tools=tool_fragments,
            ))

        try:
            await media.prepare(self._client)
            request_bytes = await limit_openai_images(
                payload, self.config, responses=True, original_sources=original_sources,
            )
            allow_negotiation = not request.metadata.get("capability_probe")
            image_retry_used = False
            while True:
                await record_wire_request(
                    payload, model=self.config.model, provider=self.config.provider_id,
                    request_id=request.request_id, request_bytes=request_bytes,
                )
                try:
                    upstream = await self._client.responses.create(**payload)
                    break
                except Exception as exc:
                    record_wire_event({
                        "diagnostic_event": "request_error",
                        "error": {"type": type(exc).__name__, "message": str(exc)},
                    })
                    if not allow_negotiation:
                        raise
                    status = self._provider_status(exc)
                    if status == 413 and not image_retry_used:
                        smaller = await retry_openai_image_payload(
                            payload, self.config, responses=True,
                            original_sources=original_sources,
                            rejected_bytes=request_bytes, error=provider_error(exc).info,
                        )
                        if smaller is None:
                            raise
                        request_bytes = smaller
                        image_retry_used = True
                        continue
                    if compatibility_fallback is not None:
                        raise
                    fallback = self._reasoning_fallback_request(payload, exc)
                    if fallback is None or media.local:
                        raise
                    from sagents.v2.model.recovery_scope import (
                        reserve_additional_request,
                    )
                    await reserve_additional_request("compatibility", purpose="responses_reasoning")
                    request_bytes = await limit_openai_images(
                        fallback, self.config, responses=True,
                        original_sources=original_sources, already_compressed=True,
                    )
                    payload = fallback
                    compatibility_fallback = {
                        "kind": "reasoning_controls_omitted",
                        "removed": ["reasoning"],
                        "provider_status": status,
                    }
            if compatibility_fallback is not None:
                self._reasoning_control_rejected = True

            async def observed_events() -> AsyncIterator[Any]:
                nonlocal response_id
                async for event in idle.iterate(upstream):
                    # A stream may emit error and close without response.failed.
                    # Capture the ID before buffering or forwarding any deltas.
                    current_id = wire_value(wire_value(event, "response"), "id")
                    if isinstance(current_id, str) and current_id:
                        response_id = current_id
                    yield event

            async def response_events() -> AsyncIterator[Any]:
                # A local video read is part of this model invocation. Hold intermediate
                # previews until the terminal output tells us whether a read is pending.
                nonlocal upstream, request_bytes, usage, response_id, idle
                if not media.local:
                    async for event in observed_events():
                        yield event
                    return
                rounds = 0
                while True:
                    rounds += 1
                    previews, event = await media.read_round(idle, observed_events())
                    if event is None:
                        return
                    response = wire_value(event, "response")
                    if wire_value(event, "type") != "response.completed":
                        yield event
                        return
                    output = wire_json_value(wire_value(response, "output") or [])
                    if not any(media.is_video_item(item) for item in output):
                        for preview in previews:
                            yield preview
                        yield event
                        return
                    response_id = wire_value(response, "id", response_id)
                    usage = self._accumulate_usage(usage, wire_value(response, "usage"))
                    await self._close_stream(upstream)
                    upstream = None
                    if wire_value(response, "status") != "completed":
                        raise stream_incomplete_error(
                            provider=self.config.provider_id, response_started=True,
                        )
                    if rounds >= self.config.max_video_rounds:
                        raise SageV2Error(RuntimeErrorInfo(
                            code="model.video_round_limit",
                            category=ErrorCategory.VALIDATION,
                            message="Video reading reached the configured request limit.",
                            safe_to_resume=True,
                        ))
                    media.remember_observations(output)
                    # Keep the snapshot after the complete video call/result
                    # pair on every client-side continuation, exactly once.
                    items = payload["input"]
                    prior = media.compact_history(items[:-1] if has_session_tail else items, output)
                    tail = items[-1:] if has_session_tail else []
                    payload["input"] = [*prior, *output, *tail]
                    limit = openai_request_limit(self.config)
                    request_bytes = openai_request_bytes(payload)
                    if request_bytes >= limit:
                        raise request_too_large(request_bytes, limit)
                    results = await media.fulfill(output, limit - request_bytes)
                    insert_at = len(payload["input"]) - len(tail)
                    payload["input"][insert_at:insert_at] = results
                    request_bytes = openai_request_bytes(payload)
                    if request_bytes > limit:
                        raise request_too_large(request_bytes, limit)
                    # Keep decoded media and encrypted history out of diagnostic payloads.
                    record_wire_event({"diagnostic_event": "video_continuation",
                                       "round": rounds, "reads": len(results),
                                       "request_bytes": request_bytes})
                    response_id = None
                    idle = StreamIdleTimeout(
                        self.config.stream_idle_timeout_seconds, provider=self.config.provider_id
                    )
                    upstream = await self._client.responses.create(**payload)

            async for event in response_events():
                record_wire_event(event)
                event_type = str(wire_value(event, "type", "") or "")
                if event_type == "response.refusal.delta":
                    refused = True
                    value = str(wire_value(event, "delta", "") or "")
                    text += value
                    if value:
                        idle.progress()
                        yield ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta=value)
                    continue
                if event_type == "response.output_text.delta":
                    delta = str(wire_value(event, "delta", "") or "")
                    if delta:
                        idle.progress()
                        text += delta
                        yield ModelStreamEvent(
                            kind=ModelEventKind.TEXT_DELTA, delta=delta
                        )
                    continue
                if event_type in {
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_text.delta",
                }:
                    delta = str(wire_value(event, "delta", "") or "")
                    if delta:
                        idle.progress()
                        item_id = wire_value(event, "item_id")
                        if item_id:
                            streamed_reasoning_ids.add(str(item_id))
                        else:
                            unattributed_reasoning = True
                        reasoning += delta
                        yield ModelStreamEvent(
                            kind=ModelEventKind.REASONING_DELTA, delta=delta
                        )
                    continue
                if event_type in {
                    "response.output_item.added", "response.output_item.done",
                } and media.is_video_item(wire_value(event, "item")):
                    idle.progress()
                    continue
                if event_type == "response.output_item.added":
                    item = wire_value(event, "item")
                    if wire_value(item, "type") not in {"message", "function_call", "reasoning"}:
                        raise SageV2Error(RuntimeErrorInfo(code="model.response_unsupported",
                            category=ErrorCategory.PROVIDER_PERMANENT,
                            message="Unsupported Responses output item", safe_to_resume=True))
                    reasoning_changed = self._record_reasoning_item(reasoning_items, item)
                    tool_changed = self._record_tool_item(tool_fragments, item, replace=False)
                    if reasoning_changed or tool_changed:
                        idle.progress()
                    continue
                if event_type == "response.function_call_arguments.delta":
                    delta = str(wire_value(event, "delta", "") or "")
                    if not delta:
                        continue
                    idle.progress()
                    key = self._tool_key(event)
                    fragment = tool_fragments.setdefault(
                        key, {"id": key, "name": "", "arguments": ""}
                    )
                    fragment["arguments"] += delta
                    continue
                if event_type == "response.output_item.done":
                    reasoning_changed = self._record_reasoning_item(
                        reasoning_items, wire_value(event, "item")
                    )
                    tool_changed = self._record_tool_item(
                        tool_fragments, wire_value(event, "item"), replace=True
                    )
                    if reasoning_changed or tool_changed:
                        idle.progress()
                    continue
                if event_type in {"response.completed", "response.incomplete"}:
                    terminal_event_received = True
                    idle.finish()
                    response = wire_value(event, "response")
                    response_id = wire_value(response, "id") or response_id
                    status = str(
                        wire_value(response, "status", "completed") or "completed"
                    )
                    finish_reason = status
                    incomplete = wire_value(response, "incomplete_details")
                    if incomplete is not None:
                        finish_reason = str(
                            wire_value(incomplete, "reason", finish_reason)
                            or finish_reason
                        )
                    raw_usage = wire_value(response, "usage")
                    usage = self._accumulate_usage(usage, raw_usage)
                    final_text = []
                    for output_item in wire_value(response, "output", ()) or ():
                        if media.is_video_item(output_item):
                            continue
                        item_type = wire_value(output_item, "type")
                        if item_type not in {"message", "function_call", "reasoning"}:
                            raise SageV2Error(RuntimeErrorInfo(code="model.response_unsupported",
                                category=ErrorCategory.PROVIDER_PERMANENT,
                                message="Unsupported Responses output item", safe_to_resume=True))
                        # Reasoning content belongs to its own output item, not
                        # the answer. Preserve it through _record_reasoning_item.
                        if item_type != "message":
                            continue
                        for block in wire_value(output_item, "content", ()) or ():
                            block_type = wire_value(block, "type")
                            if block_type == "refusal":
                                refused = True
                                final_text.append(str(wire_value(block, "refusal", "") or ""))
                            elif block_type == "output_text":
                                final_text.append(str(wire_value(block, "text", "") or ""))
                            else:
                                raise SageV2Error(RuntimeErrorInfo(code="model.response_unsupported",
                                    category=ErrorCategory.PROVIDER_PERMANENT,
                                    message="Unsupported Responses message content", safe_to_resume=True))
                    if final_text:
                        text = "".join(final_text)
                    for item in wire_value(response, "output", ()) or ():
                        self._record_reasoning_item(reasoning_items, item)
                        self._record_tool_item(tool_fragments, item, replace=True)
                    continue
                if event_type in {"response.failed", "error"} or (
                    not event_type and wire_value(event, "error")
                ):
                    failed_response = wire_value(event, "response")
                    if event_type == "response.failed":
                        terminal_event_received = True
                    if failed_response is not None:
                        response_id = wire_value(failed_response, "id") or response_id
                        raw_usage = wire_value(failed_response, "usage")
                        if raw_usage is not None:
                            usage = self._accumulate_usage(usage, raw_usage)
                    error = wire_value(event, "error") or wire_value(
                        wire_value(event, "response"), "error"
                    )
                    # SSE failures arrive after HTTP 200. Preserve the typed
                    # payload so context rejection can trigger compression.
                    raise ProviderStreamFailure(
                        str(
                            wire_value(error, "message")
                            or wire_value(event, "message")
                            or "Responses API failed"
                        ),
                        code=wire_value(error, "code")
                        or wire_value(event, "code")
                        or "response_failed",
                        body=error,
                        status_code=wire_value(error, "status_code"),
                    )
        except Exception as exc:
            if isinstance(exc, SageV2Error):
                raise stream_failure(exc.info) from exc
            raise stream_failure(provider_error(exc, response_started=idle.response_started, provider=self.config.provider_id).info) from exc
        finally:
            try:
                if upstream is not None:
                    await self._close_stream(upstream)
            finally:
                await media.cleanup(self._client)

        if not terminal_event_received:
            raise stream_failure(stream_incomplete_error(
                provider=self.config.provider_id,
                response_started=idle.response_started,
            ).info)

        # Routes without item IDs on their deltas cannot safely deduplicate
        # streamed text against completed items.
        if not unattributed_reasoning:
            fallback_delta = ""
            for item in reasoning_items.values():
                item_id = str(item.get("id") or "")
                if item_id in streamed_reasoning_ids or (not item_id and streamed_reasoning_ids):
                    continue
                summary = "".join(
                    str(wire_value(block, "text", "") or "")
                    for block in wire_value(item, "summary", ()) or ()
                    if wire_value(block, "type") == "summary_text"
                )
                fallback_delta += summary or "".join(
                    str(wire_value(block, "text", "") or "")
                    for block in wire_value(item, "content", ()) or ()
                    if wire_value(block, "type") == "reasoning_text"
                )
            if fallback_delta:
                reasoning += fallback_delta
                yield ModelStreamEvent(kind=ModelEventKind.REASONING_DELTA, delta=fallback_delta)

        calls = tuple(
            parse_tool_arguments(
                fragment["arguments"],
                tool_call_id=fragment["id"],
                name=fragment["name"],
                diagnostic_context={
                    "provider": self.config.provider_id,
                    "response_id": response_id,
                    "finish_reason": finish_reason,
                    "usage": usage.model_dump(mode="json"),
                },
            )
            for fragment in tool_fragments.values()
        )
        yield ModelStreamEvent(
            kind=ModelEventKind.COMPLETED,
            response=ModelResponse(
                response_id=response_id or new_id("model_response"),
                text=text,
                reasoning=reasoning,
                tool_calls=calls,
                finish_reason="refusal" if refused else finish_reason,
                usage=usage,
                provider_metadata={
                    "provider_id": self.config.provider_id,
                    "model": self.config.model,
                    "api": "responses",
                    **media_evidence({
                        "video_reads": media.video_reads,
                        "audio_inputs": media.audio_inputs,
                        "media_observations": media.observations,
                    }),
                    **(
                        {"compatibility_fallback": compatibility_fallback}
                        if compatibility_fallback is not None
                        else {}
                    ),
                },
                provider_state=make_provider_state(
                    "openai_responses",
                    {"reasoning_items": list(reasoning_items.values())},
                )
                if reasoning_items
                else {},
            ),
        )

    def _reasoning_fallback_request(
        self, payload: dict[str, Any], exc: Exception
    ) -> dict[str, Any] | None:
        if not self.config.reasoning_parameter_fallback:
            return None
        if self._provider_status(exc) not in {400, 422}:
            return None
        if "reasoning" not in payload:
            return None
        details = str(exc).lower()
        if "reasoning" not in details or not any(v in details for v in ("unsupported", "not supported", "unknown parameter", "unrecognized")):
            return None
        fallback = dict(payload)
        fallback.pop("reasoning", None)
        include = fallback.get("include")
        if include == ["reasoning.encrypted_content"]:
            fallback.pop("include", None)
        return fallback

    @staticmethod
    def _provider_status(exc: Exception) -> int | None:
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status_code", None)
        return status if isinstance(status, int) else None

    def _validate_request(self, request: ModelRequest) -> None:
        capabilities = self.config.capabilities
        if not capabilities.supports_multimodal_input and any(
            isinstance(block, ImageBlock)
            for message in request.messages
            for block in message.content
        ):
            raise self._capability_error("multimodal_input")
        if request.tools and not capabilities.supports_tools:
            raise self._capability_error("tools")
        if (
            request.response_schema is not None
            and not capabilities.supports_structured_output
        ):
            raise self._capability_error("structured_output")
        maximum = capabilities.max_output_tokens
        requested = request.max_output_tokens or self.config.default_max_output_tokens
        if maximum is not None and requested is not None and requested > maximum:
            from sagents.v2.contracts.errors import (
                ErrorCategory,
                RuntimeErrorInfo,
                SageV2Error,
            )

            raise SageV2Error(
                RuntimeErrorInfo(
                    code="model.output_budget_exceeded",
                    category=ErrorCategory.VALIDATION,
                    message=(
                        f"requested output tokens {requested} exceed model limit {maximum}"
                    ),
                    safe_to_resume=True,
                )
            )

    @staticmethod
    def _capability_error(capability: str):
        from sagents.v2.contracts.errors import (
            ErrorCategory,
            RuntimeErrorInfo,
            SageV2Error,
        )

        return SageV2Error(
            RuntimeErrorInfo(
                code="model.capability_unsupported",
                category=ErrorCategory.VALIDATION,
                message=f"model binding does not support {capability}",
                safe_to_resume=True,
            )
        )

    @staticmethod
    def _move_managed_sessions(
        messages: tuple[ModelMessage, ...],
    ) -> tuple[tuple[ModelMessage, ...], bool]:
        """Project only the assembler's system segment, after all step suffixes."""
        for index, message in enumerate(messages):
            if message.role != "system" or len(message.content) != 1:
                continue
            span = message.metadata.get("managed_sessions_span")
            block = message.content[0]
            if not isinstance(block, TextBlock) or not isinstance(span, (tuple, list)) or len(span) != 2:
                continue
            start, end = span
            text = block.text
            if not (isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(text)):
                continue
            snapshot = text[start:end]
            if not (snapshot.startswith("<managed_sessions>") and snapshot.endswith("</managed_sessions>")):
                continue
            # The assembler joins segments with a single newline.
            remaining = (text[:start] + text[end:].removeprefix("\n")).rstrip("\n")
            projected = list(messages)
            if remaining:
                projected[index] = message.model_copy(update={"content": (TextBlock(text=remaining),)})
            else:
                del projected[index]
            projected.append(ModelMessage(role="developer", content=(TextBlock(text=snapshot),)))
            return tuple(projected), True
        return messages, False

    @classmethod
    def _input_items(
        cls, messages: tuple[ModelMessage, ...], media: ResponsesMedia,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        start = current_turn_start([m.role for m in messages], "assistant")
        # A failed run can end with a tool attachment and no assistant response.
        # Never resolve that Run's handle for the next real user request.
        last_request = next(
            (i for i in range(len(messages) - 1, -1, -1) if is_user_request(messages[i])),
            -1,
        )
        for index, message in enumerate(messages):
            current = (
                index >= start
                and message.metadata.get("source_run_id", media.run_id) == media.run_id
                and not (is_tool_context(message) and index < last_request)
            )
            if message.role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.tool_call_id,
                        "output": cls._tool_output(message),
                    }
                )
                continue
            replayed_reasoning = False
            if message.role == "assistant":
                if receipt := media_history_text(message.metadata):
                    items.append({"role": "assistant", "content": receipt})
                state = read_provider_state(message.provider_state, "openai_responses")
                if state is not None:
                    reasoning_items = state.get("reasoning_items")
                    if isinstance(reasoning_items, list):
                        replay = [
                            dict(item)
                            for item in reasoning_items
                            if isinstance(item, dict)
                            and item.get("type") == "reasoning"
                        ]
                        items.extend(replay)
                        replayed_reasoning = bool(replay)
            if message.tool_calls:
                if message.content:
                    items.append(cls._message_item(message, media, current=current))
                items.extend(
                    {
                        "type": "function_call",
                        "call_id": call.tool_call_id,
                        "name": call.name,
                        "arguments": compact_json(call.arguments),
                    }
                    for call in message.tool_calls
                )
                continue
            if replayed_reasoning and not message.content:
                continue
            items.append(cls._message_item(message, media, current=current))
        return items

    @classmethod
    def _tool_output(cls, message: ModelMessage) -> str | list[dict[str, Any]]:
        """Keep plain Tool text as a string; emit media as structured parts."""
        blocks = [
            cls._content_block(block, role=message.role) for block in message.content
        ]
        if len(blocks) == 1 and blocks[0].get("type") == "input_text":
            return str(blocks[0]["text"])
        return blocks

    @classmethod
    def _message_item(
        cls, message: ModelMessage, media: ResponsesMedia, *, current: bool,
    ) -> dict[str, Any]:
        parts = []
        for block in message.content:
            kind = media_kind(block)
            if kind and message.role == "user":
                parts.append(media.part(kind, block, current=current))
            else:
                parts.append(cls._content_block(block, role=message.role))
        return {"type": "message", "role": message.role, "content": parts}

    @staticmethod
    def _content_block(block: Any, *, role: str) -> dict[str, Any]:
        text_type = "output_text" if role == "assistant" else "input_text"
        if isinstance(block, TextBlock):
            return {"type": text_type, "text": block.text}
        kind = media_kind(block)
        if kind is not None:
            return {"type": text_type, "text": omitted_media_text(kind)}
        if isinstance(block, ImageBlock):
            return {
                "type": "input_image",
                "image_url": block.uri,
                "detail": block.detail,
            }
        if isinstance(block, FileBlock):
            return {"type": "input_file", "file_id": block.uri}
        if isinstance(block, JsonBlock):
            return {"type": text_type, "text": compact_json(block.value)}
        if isinstance(block, ResourceRefBlock):
            return {"type": text_type, "text": f"[resource: {block.uri}]"}
        raise TypeError(f"unsupported content block {type(block)!r}")

    @staticmethod
    def _tool_definition(tool) -> dict[str, Any]:
        value: dict[str, Any] = {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.input_schema,
        }
        if tool.strict is not None:
            value["strict"] = tool.strict
        # Historical function_call_output is a string or content parts, not a
        # schema object. Advertising output_schema makes the gateway 422 the
        # next turn when it validates those stored results.
        return value

    @classmethod
    def _record_tool_item(
        cls,
        fragments: dict[str, dict[str, str]],
        item: Any,
        *,
        replace: bool,
    ) -> bool:
        if wire_value(item, "type") != "function_call":
            return False
        key = cls._tool_key(item)
        originally_present = key in fragments
        current = fragments.setdefault(key, {"id": key, "name": "", "arguments": ""})
        previous = current.copy()
        call_id = str(wire_value(item, "call_id", "") or "")
        name = str(wire_value(item, "name", "") or "")
        arguments = str(wire_value(item, "arguments", "") or "")
        if call_id:
            current["id"] = call_id
        if name:
            current["name"] = name
        if arguments and (replace or not current["arguments"]):
            current["arguments"] = arguments
        return current != previous or (bool(call_id) and not originally_present)

    @classmethod
    def _record_reasoning_item(
        cls, items: dict[str, dict[str, Any]], item: Any
    ) -> bool:
        if wire_value(item, "type") != "reasoning":
            return False
        normalized = wire_json_value(item)
        if not isinstance(normalized, dict):
            return False
        key = str(
            wire_value(item, "id", None)
            or wire_value(item, "output_index", None)
            or len(items)
        )
        previous = items.get(key, {})
        items[key] = {**previous, **normalized}
        return any(normalized.get(field) and normalized[field] != previous.get(field)
                   for field in ("summary", "content", "encrypted_content"))

    @staticmethod
    def _tool_key(value: Any) -> str:
        return str(
            wire_value(value, "item_id", None)
            or wire_value(value, "id", None)
            or wire_value(value, "call_id", None)
            or wire_value(value, "output_index", 0)
        )

    def _accumulate_usage(self, previous: UsageSummary, raw: Any) -> UsageSummary:
        current = self._usage(raw)
        if not previous.reported:
            return current
        rounds = previous.provider_usage.get("video_rounds", [previous.provider_usage])
        return UsageSummary(
            reported=True, models=current.models,
            input_tokens=previous.input_tokens + current.input_tokens,
            output_tokens=previous.output_tokens + current.output_tokens,
            cached_input_tokens=previous.cached_input_tokens + current.cached_input_tokens,
            reasoning_tokens=previous.reasoning_tokens + current.reasoning_tokens,
            provider_usage={"video_rounds": [*rounds, current.provider_usage]},
        )

    def _usage(self, raw: Any) -> UsageSummary:
        normalized = wire_json_value(raw)
        usage = canonical_token_usage(raw, input_mode="inclusive")
        return UsageSummary(
            reported=True,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            models=(self.config.model,),
            provider_usage=normalized if isinstance(normalized, dict) else {},
        )

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        closer = getattr(stream, "close", None) or getattr(stream, "aclose", None)
        if closer is None:
            return
        result = closer()
        if hasattr(result, "__await__"):
            await result
