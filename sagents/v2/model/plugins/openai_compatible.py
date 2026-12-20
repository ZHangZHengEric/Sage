"""SAgents V2 module for model/plugins/openai_compatible.py."""

from __future__ import annotations
from sagents.v2.model.failures import annotate_stream_failure

import json
from sagents.v2.model.wire_diagnostics import record_wire_event, record_wire_request

from collections.abc import AsyncIterator, Mapping
from typing import cast, Any, Literal

from openai import AsyncOpenAI
from pydantic import Field, model_validator

from sagents.v2.runtime.credentials.contracts import CredentialMaterial
from sagents.v2.model.contracts import (
    ModelCapabilities,
    ModelEventKind,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
)
from sagents.v2.model.plugins._shared.usage import canonical_token_usage
from sagents.v2.model.plugins._shared.image_limits import (
    OPENAI_INLINE_IMAGE_BYTES,
    OPENAI_INLINE_IMAGE_EDGE,
    OPENAI_MAX_IMAGES,
    OPENAI_MAX_REQUEST_BYTES,
    json_bytes,
    limit_openai_images,
    openai_request_bytes,
    openai_request_limit,
    retry_openai_image_payload,
)
from sagents.v2.contracts.common import StrictModel, new_id
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.items import (
    FileBlock,
    ImageBlock,
    JsonBlock,
    ResourceRefBlock,
    TextBlock,
    UsageSummary,
)
from sagents.v2.contracts.provider_state import (
    MAX_PROVIDER_STATE_BYTES,
    make_provider_state,
    read_provider_state,
)
from sagents.v2.model.plugins._shared.media import (
    accepts_media,
    media_kind,
    media_reference_text,
    omitted_media_text,
    omit_historical_remote_media,
    resolve_media_capabilities,
)
from sagents.v2.model.plugins._shared.stream_idle import StreamIdleTimeout
from sagents.v2.model.plugins._shared.video_storage import (
    STORAGE_OMITTED_TEXT,
    S3VideoStorageConfig,
    current_turn_start,
    publish_videos,
    redact_error_info,
    redact_signed_urls,
)
from sagents.v2.model.plugins._shared.wire import (
    parse_tool_arguments,
    provider_error,
    ProviderStreamFailure,
    stream_incomplete_error,
    minimum_reasoning_control,
    validate_extra_body,
    wire_json_value,
    wire_value,
)


_HOST_OWNED_REQUEST_FIELDS = frozenset(
    {
        "model",
        "messages",
        "stream",
        "stream_options",
        "tools",
        "tool_choice",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "response_format",
    }
)
_AUDIO_FORMATS = {"mpeg": "mp3", "x-wav": "wav", "wave": "wav", "x-m4a": "m4a"}
# Chat Completions `input_audio.data` only accepts base64 bytes, never a URL.
REMOTE_AUDIO_OMITTED_TEXT = (
    "[Audio attachment omitted: this model protocol cannot read remote audio URLs. "
    "Download the audio into the workspace and attach the file instead.]"
)


def default_chat_completion_token_field(
    model: str,
) -> Literal["max_tokens", "max_completion_tokens"]:
    """Choose the first wire field to try for an unprobed compatible route."""

    normalized = str(model or "").strip().lower()
    if normalized.startswith(("gpt-5", "o1", "o3", "o4")):
        return "max_completion_tokens"
    return "max_tokens"


class OpenAICompatibleConfig(StrictModel):
    provider_id: str = "openai-compatible"
    base_url: str
    model: str
    capabilities: ModelCapabilities
    default_max_output_tokens: int | None = Field(default=None, gt=0)
    default_temperature: float | None = None
    default_top_p: float | None = None
    reasoning_effort: str | None = None
    invocation_strategy: dict[str, Any] = Field(default_factory=dict)
    max_output_tokens_field: Literal["auto", "max_tokens", "max_completion_tokens"] = (
        "auto"
    )
    timeout_seconds: float = Field(default=120, gt=0)
    stream_idle_timeout_seconds: float | None = Field(
        default=None, gt=0, allow_inf_nan=False
    )
    max_request_bytes: int | None = Field(default=None, gt=0, le=OPENAI_MAX_REQUEST_BYTES)
    max_inline_images: int = Field(default=OPENAI_MAX_IMAGES, ge=0, le=OPENAI_MAX_IMAGES)
    max_inline_image_bytes: int = Field(default=OPENAI_INLINE_IMAGE_BYTES, gt=0, le=OPENAI_MAX_REQUEST_BYTES)
    max_inline_image_edge: int = Field(default=OPENAI_INLINE_IMAGE_EDGE, gt=0, le=65_535)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    reasoning_parameter_fallback: bool = False
    image_detail_mode: Literal["include", "omit"] = "include"
    video_url_format: Literal["video_url", "image_url"] = "video_url"
    video_storage: S3VideoStorageConfig | None = None
    max_inline_videos: int = Field(default=10, ge=1)

    @model_validator(mode="after")
    def validate_video_storage(self):
        if self.video_storage is not None and self.video_url_format != "image_url":
            raise ValueError("video_storage requires video_url_format=image_url")
        return self


class OpenAICompatibleModelProvider:
    """Chat Completions streaming adapter with normalized v2 model events."""

    plugin_id = "sage.model.openai-chat-completions"
    plugin_version = "3.0.0"
    name = "OpenAI Chat Completions"
    description = "Streams chat messages and function calls through /chat/completions."

    def __init__(
        self,
        config: OpenAICompatibleConfig,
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
        # Capability declarations describe the model, but OpenAI-compatible
        # gateways may still reject otherwise valid reasoning controls. Learn
        # that route behavior after one bounded compatibility retry so later
        # requests from the same provider instance omit the rejected fields.
        self._rejected_reasoning_controls: set[str] = set()
        # ``max_tokens`` and ``max_completion_tokens`` are both output-budget
        # fields, but compatible gateways do not expose a portable capability
        # flag for selecting between them. In auto mode, start with the model-
        # family preference, retry the alternate field only after an explicit
        # pre-stream 400/422 rejection, and remember the accepted route dialect.
        self._requires_empty_reasoning_content = False
        self._resolved_max_output_tokens_field: (
            Literal["max_tokens", "max_completion_tokens"] | None
        ) = None

    @property
    def raw_client(self) -> Any:
        """Expose the SDK client for host diagnostics and lifecycle management."""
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

    @property
    def resolved_max_output_tokens_field(
        self,
    ) -> Literal["max_tokens", "max_completion_tokens"] | None:
        """Return the field accepted by a completed request on this route."""

        return self._resolved_max_output_tokens_field

    async def capabilities(self, model_binding: str) -> ModelCapabilities:
        return self._effective_capabilities().model_copy(update={
            "supports_remote_audio_input": False,
            "media_request_bytes": openai_request_limit(self.config),
            "max_video_parts": self.config.max_inline_videos,
            "hosts_inline_video": self.config.video_storage is not None,
        })

    def _effective_capabilities(self) -> ModelCapabilities:
        # Audio/video support depends on the model behind the gateway.
        return resolve_media_capabilities(
            self.config.capabilities, native=True, default=False
        )

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        return self._stream(request)

    async def probe_capabilities(self, request):
        """Use the Chat Completions plugin probe for the legacy class name."""

        return await OpenAIChatCompletionsModelProvider.probe_capabilities(
            cast(OpenAIChatCompletionsModelProvider, self), request
        )

    def diagnostic_request(self, request: ModelRequest) -> dict[str, Any]:
        """Build the payload template before upload and request sizing."""
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                self._message(message)
                for message in omit_historical_remote_media(request.messages)
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if request.tools:
            kwargs["tools"] = []
            for tool in request.tools:
                function: dict[str, Any] = {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                }
                if tool.strict is not None:
                    function["strict"] = tool.strict
                if tool.output_schema is not None:
                    function["returns"] = tool.output_schema
                kwargs["tools"].append({"type": "function", "function": function})
            if request.tool_choice is not None:
                kwargs["tool_choice"] = request.tool_choice
        max_tokens = request.max_output_tokens or self.config.default_max_output_tokens
        if max_tokens is not None:
            kwargs[self._effective_max_output_tokens_field()] = max_tokens
        temperature = (
            request.temperature
            if request.temperature is not None
            else self.config.default_temperature
        )
        if temperature is not None:
            kwargs["temperature"] = temperature
        if self.config.default_top_p is not None:
            kwargs["top_p"] = self.config.default_top_p
        if request.response_format == "json_object":
            kwargs["response_format"] = {"type": "json_object"}
        elif request.response_schema is not None:
            if (
                self.config.invocation_strategy.get("structured_output_format")
                == "json_object"
            ):
                kwargs["response_format"] = {"type": "json_object"}
                kwargs["messages"].insert(
                    0,
                    {
                        "role": "system",
                        "content": (
                            "Return only a JSON object matching this JSON schema: "
                            + json.dumps(request.response_schema, ensure_ascii=False)
                        ),
                    },
                )
            else:
                kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "sage_response",
                        "strict": True,
                        "schema": request.response_schema,
                    },
                }
        validate_extra_body(
            self.config.extra_body,
            reserved_fields=_HOST_OWNED_REQUEST_FIELDS,
            provider=self.config.provider_id,
        )
        extra_body = dict(self.config.extra_body)
        if self.config.reasoning_effort is not None:
            extra_body.setdefault("reasoning_effort", self.config.reasoning_effort)
        if request.reasoning_mode == "minimum":
            for key in (
                "reasoning_effort",
                "thinking",
                "enable_thinking",
                "chat_template_kwargs",
            ):
                extra_body.pop(key, None)
            control, effort = minimum_reasoning_control(
                self.config.invocation_strategy, default_disable="reasoning_effort_none"
            )
            controls = {
                "omit": {},
                "reasoning_effort_none": {"reasoning_effort": "none"},
                "thinking_type_disabled": {"thinking": {"type": "disabled"}},
                "enable_thinking_false": {"enable_thinking": False},
                "thinking_false": {"thinking": False},
                "chat_template_enable_thinking_false": {
                    "chat_template_kwargs": {"enable_thinking": False}
                },
            }
            extra_body.update(controls.get(control, {}))
            if effort is not None:
                if control == "chat_template_reasoning_effort":
                    extra_body["chat_template_kwargs"] = {"reasoning_effort": effort}
                else:
                    extra_body["reasoning_effort"] = effort
        extra_body = self._without_rejected_reasoning_controls(extra_body)
        if extra_body:
            kwargs["extra_body"] = extra_body
        return kwargs

    async def _stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        """Accumulate provider deltas into one normalized completed response.

        Fragmented tool ids, names, and JSON arguments are joined by provider
        index. Canonical Runtime Item ids and lifecycle events are intentionally
        left to AgentLoopEngine.
        """

        self._validate_request(request)
        kwargs = self.diagnostic_request(request)
        media = self._wire_media(request, kwargs)
        videos = [item for item in media if item[1] == "video"]
        # Older videos beyond the inline cap become text references without uploading.
        for part, kind, mime_type, _ in videos[: max(0, len(videos) - self.config.max_inline_videos)]:
            await self._replace_with_reference(part, kind, mime_type)
        signed_urls = await self._publish_videos(videos)
        await self._limit_media_bytes(kwargs, media)
        video_parts = {id(part): part for part, *_ in videos}
        original_sources = {}
        request_bytes = await limit_openai_images(
            kwargs, self.config, responses=False, original_sources=original_sources,
            excluded_image_ids=video_parts,
        )

        upstream = None
        text = ""
        refused = False
        reasoning = ""
        reasoning_details: Any = None
        last_nonempty_reasoning_details: Any = None
        response_id = new_id("model_response")
        finish_reason = "unknown"
        usage = UsageSummary(models=(self.config.model,))
        tool_fragments: dict[int, dict[str, str]] = {}
        tool_signatures: dict[int, str] = {}
        signature_bytes = 0
        observed_choice_fields: set[str] = set()
        observed_delta_fields: set[str] = set()
        observed_delta_field_types: dict[str, set[str]] = {}
        terminal_event_received = False
        idle = StreamIdleTimeout(
            self.config.stream_idle_timeout_seconds, provider=self.config.provider_id
        )
        compatibility_fallback: dict[str, Any] | None = None
        def stream_failure(error):
            observed_usage = usage
            error = redact_error_info(error, signed_urls)
            return SageV2Error(annotate_stream_failure(
                error.model_copy(update={"metadata": {
                    **error.metadata, "request_bytes": request_bytes,
                }}), provider=self.config.provider_id, usage=observed_usage,
                response_id=response_id, terminal_received=terminal_event_received,
                text=text, reasoning=reasoning or last_nonempty_reasoning_details,
                tools={index: fragment for index, fragment in tool_fragments.items()
                       if any(fragment.values())},
            ))

        try:
            allow_negotiation = not request.metadata.get("capability_probe", False)
            async def retry_images(current, exc):
                nonlocal request_bytes
                smaller = await retry_openai_image_payload(
                    current, self.config, responses=False, original_sources=original_sources,
                    rejected_bytes=request_bytes, error=provider_error(exc).info,
                    excluded_image_ids=video_parts,
                )
                if smaller is None:
                    return False
                request_bytes = smaller
                return True

            async def prepare_attempt(current):
                nonlocal request_bytes
                request_bytes = await limit_openai_images(
                    current, self.config, responses=False, original_sources=original_sources,
                    already_compressed=True,
                    excluded_image_ids=video_parts,
                )

            async def observe_attempt(current):
                diagnostic_payload = redact_signed_urls(current, signed_urls) if signed_urls else current
                await record_wire_request(
                    diagnostic_payload, model=self.config.model, provider=self.config.provider_id,
                    request_id=request.request_id, request_bytes=request_bytes,
                )

            upstream, compatibility_fallback = await self._create_with_compatibility_negotiation(
                kwargs, observe_attempt=observe_attempt, allow_negotiation=allow_negotiation,
                retry_images=retry_images, prepare_attempt=prepare_attempt,
                signed_video_urls=signed_urls,
            )
            async for chunk in idle.iterate(upstream):
                record_wire_event(
                    redact_signed_urls(wire_json_value(chunk), signed_urls)
                    if signed_urls else chunk
                )
                failure = wire_value(chunk, "error")
                if failure:
                    raise ProviderStreamFailure(
                        str(wire_value(failure, "message") or failure),
                        code=wire_value(failure, "code") or wire_value(failure, "type"),
                        body=wire_json_value(failure),
                    )
                response_id = str(wire_value(chunk, "id") or response_id)
                raw_usage = wire_value(chunk, "usage")
                if raw_usage is not None:
                    usage = self._usage(raw_usage)
                choices = wire_value(chunk, "choices", ()) or ()
                for choice in choices:
                    observed_choice_fields.update(self._wire_field_names(choice))
                    choice_finish_reason = wire_value(choice, "finish_reason")
                    if choice_finish_reason:
                        finish_reason = str(choice_finish_reason)
                        idle.finish()
                        terminal_event_received = True
                    delta = wire_value(choice, "delta")
                    if delta is None:
                        delta = {}
                    delta_fields = self._wire_field_names(delta)
                    observed_delta_fields.update(delta_fields)
                    for field in delta_fields:
                        observed_delta_field_types.setdefault(field, set()).add(
                            self._wire_type_name(wire_value(delta, field))
                        )
                    reasoning_content = self._first_wire_text(
                        delta,
                        "reasoning_content",
                        "reasoning",
                        "thinking",
                        "analysis",
                    )
                    if not reasoning_content and not reasoning:
                        reasoning_content = self._first_wire_text(
                            wire_value(choice, "message"),
                            "reasoning_content",
                            "reasoning",
                            "thinking",
                            "analysis",
                        )
                    if reasoning_content:
                        reasoning, reasoning_delta = self._merge_stream_text(
                            reasoning, reasoning_content
                        )
                        if reasoning_delta:
                            idle.progress()
                            yield ModelStreamEvent(
                                kind=ModelEventKind.REASONING_DELTA,
                                delta=reasoning_delta,
                            )
                    latest_reasoning_details = wire_value(delta, "reasoning_details")
                    if latest_reasoning_details is None:
                        latest_reasoning_details = wire_value(
                            wire_value(choice, "message"), "reasoning_details"
                        )
                    if latest_reasoning_details is not None:
                        # Providers that stream this field commonly send a
                        # cumulative structure. Preserve the latest complete
                        # value rather than concatenating duplicate chunks.
                        reasoning_details = wire_json_value(latest_reasoning_details)
                        if (
                            reasoning_details
                            and reasoning_details != last_nonempty_reasoning_details
                        ):
                            last_nonempty_reasoning_details = reasoning_details
                            idle.progress()
                    content = self._first_wire_text(delta, "content", "text")
                    if not content and not text:
                        content = self._first_wire_text(choice, "text")
                    if not content and not text:
                        content = self._first_wire_text(
                            wire_value(choice, "message"), "content", "text"
                        )
                    if not content and not text:
                        content = self._first_wire_text(delta, "refusal")
                        refused = refused or bool(content)
                    if content:
                        idle.progress()
                        text += content
                        yield ModelStreamEvent(
                            kind=ModelEventKind.TEXT_DELTA, delta=content
                        )
                    for tool_delta in wire_value(delta, "tool_calls", ()) or ():
                        index = int(wire_value(tool_delta, "index", 0) or 0)
                        accumulator = tool_fragments.setdefault(
                            index, {"id": "", "name": "", "arguments": ""}
                        )
                        extra = wire_value(tool_delta, "extra_content")
                        google = wire_value(extra, "google")
                        if google is not None:
                            if not isinstance(google, Mapping):
                                raise self._invalid_tool_state(
                                    "invalid Google tool metadata"
                                )
                            if "thought_signature" in google:
                                signature = self._tool_signature(
                                    google["thought_signature"]
                                )
                                signature_bytes += len(signature.encode("utf-8")) - len(
                                    tool_signatures.get(index, "").encode("utf-8")
                                )
                                if signature_bytes > MAX_PROVIDER_STATE_BYTES:
                                    raise self._invalid_tool_state(
                                        "tool signatures exceed provider state limit"
                                    )
                                # Signatures are opaque snapshots, not text deltas.
                                tool_signatures[index] = signature
                        function = wire_value(tool_delta, "function")
                        for field, incoming in (
                            ("id", wire_value(tool_delta, "id")),
                            ("name", wire_value(function, "name")),
                            ("arguments", wire_value(function, "arguments")),
                        ):
                            if incoming:
                                accumulator[field], added = self._merge_stream_text(
                                    accumulator[field], str(incoming)
                                )
                                if added:
                                    idle.progress()
        except SageV2Error as exc:
            raise stream_failure(exc.info) from exc
        except Exception as exc:
            info = provider_error(exc, response_started=idle.response_started, provider=self.config.provider_id).info
            if signed_urls:
                raise stream_failure(info) from None
            raise stream_failure(info) from exc
        finally:
            if upstream is not None:
                closer = getattr(upstream, "close", None) or getattr(
                    upstream, "aclose", None
                )
                if closer is not None:
                    result = closer()
                    if hasattr(result, "__await__"):
                        await result

        if not terminal_event_received:
            raise stream_failure(stream_incomplete_error(
                provider=self.config.provider_id,
                response_started=idle.response_started,
            ).info)

        tool_calls: list[ModelToolCall] = []
        signatures_by_id: dict[str, str] = {}
        for index in sorted(tool_fragments):
            fragment = tool_fragments[index]
            tool_calls.append(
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
            )
            if index in tool_signatures:
                signatures_by_id[tool_calls[-1].tool_call_id] = tool_signatures[index]
        if tool_signatures and len({call.tool_call_id for call in tool_calls}) != len(
            tool_calls
        ):
            raise self._invalid_tool_state("signed tool calls have duplicate IDs")
        yield ModelStreamEvent(
            kind=ModelEventKind.COMPLETED,
            response=ModelResponse(
                response_id=response_id,
                text=text,
                reasoning=reasoning,
                tool_calls=tuple(tool_calls),
                finish_reason="refusal" if refused else finish_reason,
                usage=usage,
                provider_metadata={
                    "provider_id": self.config.provider_id,
                    "model": self.config.model,
                    **(
                        {"compatibility_fallback": compatibility_fallback}
                        if compatibility_fallback is not None
                        else {}
                    ),
                },
                provider_state=make_provider_state(
                    "openai_compatible",
                    {
                        **({"reasoning_content": reasoning} if reasoning else {}),
                        **(
                            {"reasoning_details": reasoning_details}
                            if reasoning_details is not None
                            else {}
                        ),
                        **(
                            {"tool_call_thought_signatures": signatures_by_id}
                            if signatures_by_id
                            else {}
                        ),
                    },
                )
                if reasoning or reasoning_details is not None or signatures_by_id
                else {},
            ),
        )

    async def _create_with_compatibility_negotiation(
        self,
        kwargs: dict[str, Any],
        *, observe_attempt, allow_negotiation: bool = True, retry_images=None, prepare_attempt=None,
        signed_video_urls=frozenset(),
    ) -> tuple[Any, dict[str, Any] | None]:
        """Create one stream with bounded pre-stream dialect negotiation."""

        current = kwargs
        fallbacks: list[dict[str, Any]] = []
        reasoning_fallback_used = False
        token_fallback_used = False
        history_fallback_used = False
        while True:
            if fallbacks and fallbacks[-1]["kind"] != "image_references":
                from sagents.v2.model.recovery_scope import reserve_additional_request
                await reserve_additional_request("compatibility", purpose=f"compatibility:{fallbacks[-1]['kind']}")
                if prepare_attempt is not None:
                    await prepare_attempt(current)
            try:
                await observe_attempt(current)
                upstream = await self._client.chat.completions.create(**current)
                self._learn_output_token_field(current)
                if history_fallback_used:
                    self._requires_empty_reasoning_content = True
                if not fallbacks:
                    return upstream, None
                if len(fallbacks) == 1:
                    return upstream, fallbacks[0]
                return upstream, {
                    "kind": "provider_dialect_negotiated",
                    "attempts": fallbacks,
                }
            except Exception as exc:
                record_wire_event(
                    {
                        "diagnostic_event": "request_error",
                        "error": {
                            "type": type(exc).__name__,
                            "message": redact_signed_urls(str(exc), signed_video_urls),
                        },
                    }
                )
                if not allow_negotiation:
                    raise
                if self._provider_status(exc) == 413:
                    if retry_images is not None and await retry_images(current, exc):
                        retry_images = None
                        fallbacks.append({"kind": "image_references", "provider_status": 413})
                        continue
                    raise
                if not history_fallback_used:
                    fallback = self._reasoning_history_fallback_request(current, exc)
                    if fallback is not None:
                        current = fallback
                        history_fallback_used = True
                        fallbacks.append(
                            {
                                "kind": "empty_reasoning_content_supplied",
                                "provider_status": self._provider_status(exc),
                            }
                        )
                        continue
                if not token_fallback_used:
                    fallback, change = self._token_field_fallback_request(current, exc)
                    if fallback is not None:
                        current = fallback
                        token_fallback_used = True
                        fallbacks.append(change)
                        continue
                if not reasoning_fallback_used:
                    fallback, removed = self._reasoning_fallback_request(current, exc)
                    if fallback is not None:
                        current = fallback
                        reasoning_fallback_used = True
                        self._rejected_reasoning_controls.update(removed)
                        fallbacks.append(
                            {
                                "kind": "reasoning_controls_omitted",
                                "removed": sorted(removed),
                                "provider_status": self._provider_status(exc),
                            }
                        )
                        continue
                raise

    def _reasoning_history_fallback_request(self, kwargs, exc):
        # Host-generated tool history (e.g. memory recall) has no model reasoning.
        # Negotiate only after an explicit pre-stream rejection, preserving every
        # real reasoning value. Never send this extension to unrelated providers.
        if self._provider_status(exc) not in {400, 422}:
            return None
        message = str(exc).lower()
        if "reasoning_content" not in message or "must be passed back" not in message:
            return None
        messages = kwargs.get("messages", ())
        missing = [
            item
            for item in messages
            if item.get("role") == "assistant" and item.get("reasoning_content") is None
        ]
        if not missing:
            return None
        return {
            **kwargs,
            "messages": [
                {**item, "reasoning_content": ""}
                if item.get("role") == "assistant"
                and item.get("reasoning_content") is None
                else item
                for item in messages
            ],
        }

    def _effective_max_output_tokens_field(
        self,
    ) -> Literal["max_tokens", "max_completion_tokens"]:
        configured = self.config.max_output_tokens_field
        if configured != "auto":
            return configured
        return self._resolved_max_output_tokens_field or (
            default_chat_completion_token_field(self.config.model)
        )

    def _learn_output_token_field(self, kwargs: Mapping[str, Any]) -> None:
        if self.config.max_output_tokens_field != "auto":
            return
        for field in ("max_tokens", "max_completion_tokens"):
            if field in kwargs:
                self._resolved_max_output_tokens_field = field
                return

    def _token_field_fallback_request(
        self,
        kwargs: dict[str, Any],
        exc: Exception,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Swap output-budget wire fields after a compatible-route rejection."""

        if self.config.max_output_tokens_field != "auto":
            return None, {}
        status = self._provider_status(exc)
        if status not in {400, 422} or not self._token_field_rejection(exc):
            return None, {}
        current = next(
            (
                field
                for field in ("max_tokens", "max_completion_tokens")
                if field in kwargs
            ),
            None,
        )
        if current is None:
            return None, {}
        alternate = "max_completion_tokens" if current == "max_tokens" else "max_tokens"
        fallback = dict(kwargs)
        value = fallback.pop(current)
        fallback[alternate] = value
        return fallback, {
            "kind": "output_token_field_switched",
            "from": current,
            "to": alternate,
            "provider_status": status,
        }

    @staticmethod
    def _token_field_rejection(exc: Exception) -> bool:
        text = str(exc).lower()
        if "max_tokens" in text or "max_completion_tokens" in text:
            return True
        # Do not reinterpret an error that explicitly identifies a different
        # optional parameter. Generic compatible-gateway rejections often hide
        # the rejected field, so those remain eligible for one bounded retry.
        unrelated = (
            "response_format",
            "temperature",
            "top_p",
            "tool_choice",
            "tools",
            "reasoning_effort",
            "enable_thinking",
            "credential",
            "api key",
            "authentication",
            "authorization",
        )
        if any(name in text for name in unrelated):
            return False
        return any(
            marker in text
            for marker in (
                "provider rejected",
                "request rejected",
                "bad request",
                "unprocessable entity",
            )
        )

    def _reasoning_fallback_request(
        self,
        kwargs: dict[str, Any],
        exc: Exception,
    ) -> tuple[dict[str, Any] | None, set[str]]:
        """Remove rejected optional reasoning controls and retry exactly once."""

        if not self.config.reasoning_parameter_fallback:
            return None, set()
        if self._provider_status(exc) not in {400, 422}:
            return None, set()
        extra_body = kwargs.get("extra_body")
        if not isinstance(extra_body, Mapping):
            return None, set()
        cleaned, removed = self._strip_reasoning_controls(dict(extra_body))
        if not removed:
            return None, set()
        fallback = dict(kwargs)
        if cleaned:
            fallback["extra_body"] = cleaned
        else:
            fallback.pop("extra_body", None)
        return fallback, removed

    def _without_rejected_reasoning_controls(
        self, extra_body: dict[str, Any]
    ) -> dict[str, Any]:
        if not self._rejected_reasoning_controls:
            return extra_body
        cleaned = dict(extra_body)
        for name in self._rejected_reasoning_controls:
            if name == "chat_template_kwargs.enable_thinking":
                template = cleaned.get("chat_template_kwargs")
                if isinstance(template, Mapping):
                    template = dict(template)
                    template.pop("enable_thinking", None)
                    if template:
                        cleaned["chat_template_kwargs"] = template
                    else:
                        cleaned.pop("chat_template_kwargs", None)
                continue
            cleaned.pop(name, None)
        return cleaned

    @staticmethod
    def _strip_reasoning_controls(
        extra_body: dict[str, Any],
    ) -> tuple[dict[str, Any], set[str]]:
        cleaned = dict(extra_body)
        removed: set[str] = set()
        for name in ("reasoning_effort", "enable_thinking", "thinking"):
            if name in cleaned:
                cleaned.pop(name, None)
                removed.add(name)
        template = cleaned.get("chat_template_kwargs")
        if isinstance(template, Mapping) and "enable_thinking" in template:
            template = dict(template)
            template.pop("enable_thinking", None)
            removed.add("chat_template_kwargs.enable_thinking")
            if template:
                cleaned["chat_template_kwargs"] = template
            else:
                cleaned.pop("chat_template_kwargs", None)
        return cleaned, removed

    @staticmethod
    def _provider_status(exc: Exception) -> int | None:
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status_code", None)
        return status if isinstance(status, int) else None

    @classmethod
    def _first_wire_text(cls, value: Any, *names: str) -> str:
        if value is None:
            return ""
        for name in names:
            item = wire_value(value, name)
            text = cls._coerce_wire_text(item)
            if text:
                return text
        return ""

    def _usage(self, raw: Any) -> UsageSummary:
        """Normalize common Chat Completions and Responses-style usage keys."""

        normalized = wire_json_value(raw)
        usage = canonical_token_usage(raw, input_mode="auto")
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
    def _merge_stream_text(accumulated: str, incoming: str) -> tuple[str, str]:
        """Normalize providers that stream cumulative reasoning snapshots."""

        if accumulated and incoming.startswith(accumulated):
            return incoming, incoming[len(accumulated) :]
        return accumulated + incoming, incoming

    @classmethod
    def _coerce_wire_text(cls, value: Any) -> str:
        """Accept common structured Chat Completions content-part shapes."""

        if isinstance(value, str):
            return value
        if isinstance(value, (list, tuple)):
            return "".join(cls._coerce_wire_text(item) for item in value)
        if isinstance(value, Mapping):
            part_type = str(value.get("type") or "").lower()
            if part_type and part_type not in {
                "text",
                "output_text",
                "reasoning",
                "reasoning_text",
                "thinking",
            }:
                return ""
            for key in ("text", "content", "value"):
                text = cls._coerce_wire_text(value.get(key))
                if text:
                    return text
            return ""
        dumper = getattr(value, "model_dump", None)
        if callable(dumper):
            dumped = dumper(exclude_none=True)
            if isinstance(dumped, Mapping):
                return cls._coerce_wire_text(dumped)
        return ""

    @staticmethod
    def _wire_field_names(value: Any) -> set[str]:
        if isinstance(value, Mapping):
            return {str(key) for key in value}
        dumper = getattr(value, "model_dump", None)
        if callable(dumper):
            dumped = dumper(exclude_none=True)
            if isinstance(dumped, dict):
                return {str(key) for key in dumped}
        attributes = getattr(value, "__dict__", None)
        if isinstance(attributes, dict):
            return {str(key) for key in attributes if not str(key).startswith("_")}
        return set()

    @staticmethod
    def _wire_type_name(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, str):
            return "string"
        if isinstance(value, Mapping):
            return "object"
        if isinstance(value, (list, tuple)):
            return "array"
        return type(value).__name__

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
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="model.output_budget_exceeded",
                    category=ErrorCategory.VALIDATION,
                    message=f"requested output tokens {requested} exceed model limit {maximum}",
                    safe_to_resume=True,
                )
            )

    @staticmethod
    def _capability_error(capability: str) -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code="model.capability_unsupported",
                category=ErrorCategory.VALIDATION,
                message=f"model binding does not support {capability}",
                safe_to_resume=True,
            )
        )

    @staticmethod
    def _wire_media(request: ModelRequest, kwargs: dict[str, Any]) -> list[tuple[dict, str, str, bool]]:
        """Pair audio/video wire parts with their MIME type and current-turn flag."""
        turn_start = current_turn_start(
            [message.role for message in request.messages], "assistant"
        )
        # Structured-output fallbacks may prepend system messages.
        wire_messages = kwargs["messages"][len(kwargs["messages"]) - len(request.messages):]
        media = []
        for index, (message, wire) in enumerate(
            zip(request.messages, wire_messages, strict=True)
        ):
            parts = wire.get("content")
            if not isinstance(parts, list):
                continue
            for block, part in zip(message.content, parts, strict=True):
                kind = media_kind(block)
                if kind is not None and part["type"] != "text":
                    media.append((part, kind, block.mime_type or "", index >= turn_start))
        return media

    @staticmethod
    def _media_source(part: dict[str, Any]) -> tuple[str | None, str | None]:
        """Return the inline base64 payload or the remote URL of one wire part."""
        if part["type"] == "input_audio":
            return part["input_audio"]["data"], None
        url = part[part["type"]]["url"]
        header, _, data = url.partition(",")
        if header.startswith("data:") and header.endswith(";base64"):
            return data, None
        return None, url

    async def _replace_with_reference(self, part: dict[str, Any], kind, mime_type: str) -> None:
        data, uri = self._media_source(part)
        text = await media_reference_text(kind, mime_type, data=data, uri=uri)
        part.clear()
        part.update(type="text", text=text)

    async def _publish_videos(self, videos) -> frozenset[str]:
        if self.config.video_storage is None:
            return frozenset()
        parts = [
            (part, mime_type, current)
            for part, _, mime_type, current in videos
            if part["type"] == "image_url"
        ]
        inline = {
            part["image_url"]["url"]: mime_type
            for part, mime_type, _ in parts
            if part["image_url"]["url"].startswith("data:")
        }
        signed = await publish_videos(
            self.config.video_storage, inline,
            required={part["image_url"]["url"] for part, _, current in parts if current},
        )
        omitted = 0
        for part, _, _ in parts:
            url = part["image_url"]["url"]
            if url in signed:
                part["image_url"]["url"] = signed[url]
            elif url in inline:
                part.clear()
                part.update(type="text", text=STORAGE_OMITTED_TEXT)
                omitted += 1
        if omitted:
            record_wire_event({"diagnostic_event": "video_storage_omitted", "videos": omitted})
        return frozenset(signed.values())

    async def _limit_media_bytes(self, kwargs: dict[str, Any], media) -> None:
        """Turn the oldest inline audio/video into references until the request fits."""
        limit = openai_request_limit(self.config)
        size = openai_request_bytes(kwargs)
        for part, kind, mime_type, _ in media:
            if size <= limit:
                return
            if part["type"] == "text" or self._media_source(part)[0] is None:
                continue
            before = json_bytes(part)
            await self._replace_with_reference(part, kind, mime_type)
            size -= before - json_bytes(part)

    def _message(self, message: ModelMessage) -> dict[str, Any]:
        value: dict[str, Any] = {
            "role": "system" if message.role == "developer" else message.role
        }
        signatures: dict[str, str] = {}
        if message.role == "assistant":
            state = read_provider_state(message.provider_state, "openai_compatible")
            if state is not None:
                for key in ("reasoning_content", "reasoning_details"):
                    if key in state:
                        value[key] = state[key]
                if "tool_call_thought_signatures" in state:
                    raw = state["tool_call_thought_signatures"]
                    call_ids = [call.tool_call_id for call in message.tool_calls]
                    if (
                        not isinstance(raw, Mapping)
                        or not set(raw).issubset(call_ids)
                        or len(set(call_ids)) != len(call_ids)
                    ):
                        raise self._invalid_tool_state(
                            "tool signature state does not match calls"
                        )
                    signatures = {
                        key: self._tool_signature(signature)
                        for key, signature in raw.items()
                    }
        if message.role == "assistant" and self._requires_empty_reasoning_content:
            if value.get("reasoning_content") is None:
                value["reasoning_content"] = ""
        if message.role == "tool":
            value["tool_call_id"] = message.tool_call_id
        if message.tool_calls:
            value["tool_calls"] = [
                {
                    "id": call.tool_call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(
                            call.arguments,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ),
                    },
                    **(
                        {
                            "extra_content": {
                                "google": {
                                    "thought_signature": signatures[call.tool_call_id]
                                }
                            }
                        }
                        if call.tool_call_id in signatures
                        else {}
                    ),
                }
                for call in message.tool_calls
            ]
        parts = [self._content_block(block) for block in message.content]
        if len(parts) == 1 and parts[0].get("type") == "text":
            value["content"] = parts[0]["text"]
        elif not parts:
            # Tool-call-only assistant turns have no content blocks. An empty
            # parts array is rejected by several OpenAI-compatible providers
            # (Moonshot/Kimi via gateways: "content parts is empty"); the
            # wire-compatible encoding of "no content" is an empty string.
            value["content"] = ""
        else:
            value["content"] = parts
        return value

    @staticmethod
    def _invalid_tool_state(message: str) -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code="model.provider_state_invalid",
                category=ErrorCategory.VALIDATION,
                message=message,
                safe_to_resume=True,
            )
        )

    @classmethod
    def _tool_signature(cls, value: object) -> str:
        if not isinstance(value, str) or not value:
            raise cls._invalid_tool_state("thought_signature must be a nonempty string")
        if len(value.encode("utf-8")) > MAX_PROVIDER_STATE_BYTES:
            raise cls._invalid_tool_state(
                "thought_signature exceeds provider state limit"
            )
        return value

    def _content_block(self, block) -> dict[str, Any]:
        if isinstance(block, TextBlock):
            return {"type": "text", "text": block.text}
        if isinstance(block, ImageBlock):
            image_url = {"url": block.uri}
            if self.config.image_detail_mode == "include":
                image_url["detail"] = block.detail
            return {
                "type": "image_url",
                "image_url": image_url,
            }
        kind = media_kind(block)
        if kind is not None:
            if not accepts_media(self._effective_capabilities(), kind):
                return {"type": "text", "text": omitted_media_text(kind)}
            if kind == "video":
                field = self.config.video_url_format
                return {"type": field, field: {"url": block.uri}}
            data = block.uri
            mime_type = block.mime_type or ""
            if not (data.startswith("data:") and ";base64," in data):
                return {"type": "text", "text": REMOTE_AUDIO_OMITTED_TEXT}
            header, data = data.split(",", 1)
            mime_type = header[5:].split(";", 1)[0] or mime_type
            subtype = mime_type.partition("/")[2].lower()
            audio_format = _AUDIO_FORMATS.get(subtype, subtype)
            return {
                "type": "input_audio",
                "input_audio": {"data": data, "format": audio_format},
            }
        if isinstance(block, FileBlock):
            return {"type": "file", "file": {"file_id": block.uri}}
        if isinstance(block, JsonBlock):
            return {
                "type": "text",
                "text": json.dumps(block.value, ensure_ascii=False),
            }
        if isinstance(block, ResourceRefBlock):
            return {"type": "text", "text": f"[resource: {block.uri}]"}
        raise TypeError(f"unsupported content block {type(block)!r}")


class OpenAIChatCompletionsConfig(OpenAICompatibleConfig):
    """Explicitly named configuration for the Chat Completions wire protocol.

    `OpenAICompatibleConfig` remains a source-compatible alias for hosts that
    already use the v2 preview API.  New manifests should use the explicit
    `openai-chat-completions` provider id so the selected wire protocol is not
    ambiguous.
    """

    provider_id: str = "openai-chat-completions"


class OpenAIChatCompletionsModelProvider(OpenAICompatibleModelProvider):
    """Named Chat Completions adapter; behavior is implemented by its base."""

    plugin_id = "sage.model.openai-chat-completions"
    plugin_version = "3.0.0"
    name = "OpenAI Chat Completions"
    description = "Streams chat messages and function calls through /chat/completions."

    @classmethod
    def apply_capability_profile(cls, config, profile):
        """Apply this plugin's opaque persisted invocation strategy."""

        strategy = profile.invocation_strategy
        extra_body = dict(config.extra_body)
        reasoning_effort = config.reasoning_effort
        if reasoning_effort is None:
            disable = strategy.get("reasoning_disable_strategy", "omit")
            disable_extras = {
                "omit": {},
                "reasoning_effort_none": {"reasoning_effort": "none"},
                "thinking_type_disabled": {"thinking": {"type": "disabled"}},
                "enable_thinking_false": {"enable_thinking": False},
                "thinking_false": {"thinking": False},
                "chat_template_enable_thinking_false": {
                    "chat_template_kwargs": {"enable_thinking": False}
                },
            }
            extra_body.update(disable_extras.get(disable, {}))
        elif strategy.get("reasoning_effort_strategy") == (
            "chat_template_reasoning_effort"
        ):
            extra_body["chat_template_kwargs"] = {
                "thinking": True,
                "reasoning_effort": reasoning_effort,
            }
            reasoning_effort = None
        return config.model_copy(
            update={
                "invocation_strategy": dict(profile.invocation_strategy),
                "default_max_output_tokens": min(
                    config.default_max_output_tokens
                    or profile.effective_max_output_tokens,
                    profile.effective_max_output_tokens,
                ),
                "max_output_tokens_field": strategy.get(
                    "max_output_tokens_field", config.max_output_tokens_field
                ),
                "image_detail_mode": strategy.get(
                    "image_detail_mode", config.image_detail_mode
                ),
                "reasoning_effort": reasoning_effort,
                "extra_body": extra_body,
            }
        )

    async def probe_capabilities(self, request):
        """Probe Chat Completions only and return its reusable wire strategy."""

        from sagents.v2.model.capability_probe import (
            capability_probe_config,
            ModelCapabilityProbeStatus,
            model_capability_profile,
            negotiate_model_output_limit,
            probe_model_capabilities,
            probe_model_multimodal,
            probe_model_reasoning_controls,
        )

        probe_config = capability_probe_config(self.config)
        effective, _ = await negotiate_model_output_limit(self, request)
        maximum_field = (
            self.resolved_max_output_tokens_field
            or default_chat_completion_token_field(self.config.model)
        )

        def clone(
            *,
            reasoning_effort: str | None = None,
            extra_body: dict[str, Any] | None = None,
            image_detail_mode: Literal["include", "omit"] = "include",
        ):
            config = probe_config.model_copy(
                update={
                    "default_max_output_tokens": effective,
                    "max_output_tokens_field": maximum_field,
                    "reasoning_effort": reasoning_effort,
                    "extra_body": dict(extra_body or {}),
                    "image_detail_mode": image_detail_mode,
                    "invocation_strategy": {},
                }
            )
            return self.__class__(config, client=self.raw_client)

        model_provider = clone()
        report = await probe_model_capabilities(
            model_provider,
            model_binding=request.model_binding,
            max_output_tokens=effective,
            timeout_seconds=request.timeout_seconds,
            media_inputs=(
                ("audio_input", "video_input")
                if self.config.video_storage is None else ("audio_input",)
            ),
            hosted_video=self.config.video_storage is not None,
        )
        image_detail_mode = "include"
        current_multimodal = report.outcome("multimodal")
        if not current_multimodal.supported:
            alternate = await probe_model_multimodal(
                clone(image_detail_mode="omit"),
                model_binding=request.model_binding,
                max_output_tokens=effective,
                timeout_seconds=request.timeout_seconds,
            )
            if alternate.supported:
                image_detail_mode = "omit"
                outcomes = tuple(
                    alternate if value.name == "multimodal" else value
                    for value in report.outcomes
                )
                successful = tuple(value.name for value in outcomes if value.supported)
                failed = tuple(
                    value.name
                    for value in outcomes
                    if value.status
                    in {
                        ModelCapabilityProbeStatus.ERROR,
                        ModelCapabilityProbeStatus.UNSUPPORTED,
                    }
                )
                report = report.model_copy(
                    update={
                        "outcomes": outcomes,
                        "successful_probes": successful,
                        "failed_probes": failed,
                        "supports_multimodal": True,
                    }
                )

        disable_extras = {
            "omit": {},
            "reasoning_effort_none": {"reasoning_effort": "none"},
            "thinking_type_disabled": {"thinking": {"type": "disabled"}},
            "enable_thinking_false": {"enable_thinking": False},
            "thinking_false": {"thinking": False},
            "chat_template_enable_thinking_false": {
                "chat_template_kwargs": {"enable_thinking": False}
            },
        }

        def reasoning_provider(strategy: str, effort: str | None):
            if effort is not None:
                if strategy == "chat_template_reasoning_effort":
                    return clone(
                        extra_body={
                            "chat_template_kwargs": {
                                "thinking": True,
                                "reasoning_effort": effort,
                            }
                        }
                    )
                return clone(reasoning_effort=effort)
            return clone(extra_body=disable_extras[strategy])

        reasoning, reasoning_metadata = await probe_model_reasoning_controls(
            base_provider=model_provider,
            provider_factory=reasoning_provider,
            report=report,
            request=request,
            max_output_tokens=effective,
            disable_strategies=tuple(disable_extras),
            effort_strategies=(
                "reasoning_effort",
                "chat_template_reasoning_effort",
            ),
        )
        return model_capability_profile(
            plugin_id=self.plugin_id,
            plugin_version=self.plugin_version,
            protocol="openai-chat-completions",
            request=request,
            effective_max_output_tokens=effective,
            report=report,
            reasoning=reasoning,
            invocation_strategy={
                "max_output_tokens_field": maximum_field,
                "image_transport": "data_uri",
                "image_detail_mode": image_detail_mode,
                "reasoning_disable_strategy": reasoning_metadata["disable_strategy"],
                "reasoning_behavior": reasoning_metadata["behavior"],
                "reasoning_effort_strategy": reasoning_metadata["effort_strategy"],
                "supported_reasoning_efforts": reasoning_metadata["supported_efforts"],
                "text_only_reasoning_efforts": reasoning_metadata["text_only_efforts"],
                "unsupported_reasoning_efforts": reasoning_metadata[
                    "unsupported_efforts"
                ],
                "supports_json_object": report.supports_json_object,
                "structured_output_format": (
                    "json_schema"
                    if report.supports_structured_output
                    else "json_object"
                    if report.supports_json_object
                    else None
                ),
                "auxiliary_json_compatible": bool(
                    reasoning_metadata["auxiliary_json"].get("status") == "supported"
                ),
            },
        )
