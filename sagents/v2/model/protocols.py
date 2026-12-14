"""Protocol metadata and constructors used by registered model plugins.

This module does not select a provider. Selection belongs to
``ModelProviderRegistry``; each registration calls the constructor only after
the extension resolver has selected its stable plugin ID.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal, cast

from pydantic import Field

from sagents.v2.contracts.common import StrictModel
from sagents.v2.model.capability_contracts import ModelCapabilityProfile
from sagents.v2.model.contracts import ModelCapabilities
from sagents.v2.model.plugins.anthropic_messages import (
    AnthropicMessagesConfig,
    AnthropicMessagesModelProvider,
)
from sagents.v2.model.plugins.gemini_generate_content import (
    GeminiGenerateContentConfig,
    GeminiGenerateContentModelProvider,
)
from sagents.v2.model.plugins.openai_compatible import (
    OpenAIChatCompletionsConfig,
    OpenAIChatCompletionsModelProvider,
)
from sagents.v2.model.plugins.openai_responses import (
    OpenAIResponsesConfig,
    OpenAIResponsesModelProvider,
)
from sagents.v2.model.provider import ModelProvider
from sagents.v2.package.manifest.models import ModelRoute
from sagents.v2.runtime.artifact.video_storage import S3VideoStorageConfig
from sagents.v2.runtime.credentials.contracts import CredentialMaterial


class BuiltinModelProtocol(str, Enum):
    """Stable protocol ids accepted by `ModelRoute.provider`."""

    OPENAI_CHAT_COMPLETIONS = "openai-chat-completions"
    OPENAI_RESPONSES = "openai-responses"
    ANTHROPIC_MESSAGES = "anthropic-messages"
    GEMINI_GENERATE_CONTENT = "gemini-generate-content"


_PROTOCOL_PROVIDERS = {
    BuiltinModelProtocol.OPENAI_CHAT_COMPLETIONS: OpenAIChatCompletionsModelProvider,
    BuiltinModelProtocol.OPENAI_RESPONSES: OpenAIResponsesModelProvider,
    BuiltinModelProtocol.ANTHROPIC_MESSAGES: AnthropicMessagesModelProvider,
    BuiltinModelProtocol.GEMINI_GENERATE_CONTENT: GeminiGenerateContentModelProvider,
}


class ModelProtocolDescriptor(StrictModel):
    """Non-secret metadata that hosts can expose in settings and diagnostics."""

    protocol: BuiltinModelProtocol
    name: str
    value: str
    default_base_url: str
    aliases: tuple[str, ...] = ()
    config_driven: bool = True
    capabilities: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def plugin_id(self) -> str:
        return _PROTOCOL_PROVIDERS[self.protocol].plugin_id


_DESCRIPTORS = (
    ModelProtocolDescriptor(
        protocol=BuiltinModelProtocol.OPENAI_CHAT_COMPLETIONS,
        name=OpenAIChatCompletionsModelProvider.name,
        value=OpenAIChatCompletionsModelProvider.description,
        default_base_url="https://api.openai.com/v1",
        aliases=(
            "openai-compatible",
            "chat-completions",
            "completions",
            "orcarouter",
        ),
        capabilities=("streaming", "tools", "structured-output", "multimodal"),
    ),
    ModelProtocolDescriptor(
        protocol=BuiltinModelProtocol.OPENAI_RESPONSES,
        name=OpenAIResponsesModelProvider.name,
        value=OpenAIResponsesModelProvider.description,
        default_base_url="https://api.openai.com/v1",
        aliases=("responses",),
        capabilities=(
            "streaming",
            "tools",
            "structured-output",
            "reasoning",
            "multimodal",
        ),
        notes=("Sage keeps the authoritative conversation ledger by default.",),
    ),
    ModelProtocolDescriptor(
        protocol=BuiltinModelProtocol.ANTHROPIC_MESSAGES,
        name=AnthropicMessagesModelProvider.name,
        value=AnthropicMessagesModelProvider.description,
        default_base_url="https://api.anthropic.com",
        aliases=("anthropic", "claude", "claude-messages"),
        capabilities=(
            "streaming",
            "tools",
            "structured-output",
            "reasoning",
            "multimodal",
        ),
    ),
    ModelProtocolDescriptor(
        protocol=BuiltinModelProtocol.GEMINI_GENERATE_CONTENT,
        name=GeminiGenerateContentModelProvider.name,
        value=GeminiGenerateContentModelProvider.description,
        default_base_url="https://generativelanguage.googleapis.com/v1beta",
        aliases=("gemini", "google-gemini", "generate-content"),
        capabilities=(
            "streaming",
            "tools",
            "structured-output",
            "reasoning",
            "multimodal",
        ),
    ),
)


def model_protocol_descriptors() -> tuple[ModelProtocolDescriptor, ...]:
    return _DESCRIPTORS


def model_protocol_implementation(protocol: BuiltinModelProtocol):
    """Return the implementation class registered for one built-in protocol."""

    return _PROTOCOL_PROVIDERS[protocol]


def resolve_model_protocol(provider_id: str) -> BuiltinModelProtocol:
    normalized = provider_id.strip().lower()
    for descriptor in _DESCRIPTORS:
        if normalized in {descriptor.protocol.value, *descriptor.aliases}:
            return descriptor.protocol
    raise ValueError(f"unknown built-in model protocol {provider_id!r}")


def model_protocol_descriptor(provider_id: str) -> ModelProtocolDescriptor:
    protocol = resolve_model_protocol(provider_id)
    return next(value for value in _DESCRIPTORS if value.protocol == protocol)


def model_protocol_default_base_url(provider_id: str) -> str:
    """Return the default endpoint for a protocol id or provider alias."""
    if provider_id.strip().lower() == "orcarouter":
        return "https://api.orcarouter.ai/v1"
    return model_protocol_descriptor(provider_id).default_base_url


def create_registered_model_provider(
    route: ModelRoute,
    credential: CredentialMaterial | None = None,
    *,
    client: Any | None = None,
    provider_instance_id: str | None = None,
    capability_profile: ModelCapabilityProfile | None = None,
    video_storage: S3VideoStorageConfig | None = None,
) -> ModelProvider:
    """Construct the implementation selected by a real plugin registration."""

    protocol = resolve_model_protocol(route.provider)
    implementation = _PROTOCOL_PROVIDERS[protocol]
    capability_profile = capability_profile or route.capability_profile
    if capability_profile is not None:
        if capability_profile.protocol != protocol.value:
            raise ValueError("model capability profile protocol does not match route")
        if capability_profile.plugin_id != implementation.plugin_id:
            raise ValueError("model capability profile owner does not match route")
        if capability_profile.plugin_version != implementation.plugin_version:
            raise ValueError("model capability profile version is stale")
    declaration = route.capabilities
    capabilities = ModelCapabilities(
        supports_streaming=True,
        supports_tools=bool(declaration.tool_calling),
        supports_parallel_tool_calls=bool(declaration.parallel_tool_calls),
        supports_reasoning=bool(declaration.reasoning),
        supports_multimodal_input=bool(declaration.multimodal),
        supports_audio_input=(
            capability_profile.media_support("audio_input")
            if declaration.audio_input is None and capability_profile is not None
            else declaration.audio_input
        ),
        supports_video_input=(
            capability_profile.media_support("video_input")
            if declaration.video_input is None and capability_profile is not None
            else declaration.video_input
        ),
        supports_structured_output=bool(declaration.structured_output),
        max_input_tokens=route.limits.context_window,
        max_output_tokens=route.limits.max_output_tokens,
    )
    common = {
        "provider_id": provider_instance_id or route.provider,
        "base_url": route.base_url or model_protocol_default_base_url(route.provider),
        "model": route.model,
        "capabilities": capabilities,
        "default_max_output_tokens": route.request.max_output_tokens,
        "default_temperature": route.request.temperature,
        "default_top_p": route.request.top_p,
    }
    if common["default_max_output_tokens"] is None:
        # Preserve protocol-specific defaults (Anthropic requires a positive
        # max_tokens) when a catalog/manifest leaves the request limit unset.
        common.pop("default_max_output_tokens")
    extra = dict(route.request.extra)
    if {"video_storage", "video_storage_profile"}.intersection(extra):
        raise ValueError("Video storage must be resolved by the model host.")
    if video_storage is not None and protocol not in {
        BuiltinModelProtocol.OPENAI_CHAT_COMPLETIONS,
        BuiltinModelProtocol.GEMINI_GENERATE_CONTENT,
    }:
        raise ValueError("This model protocol does not support hosted video.")
    common["stream_idle_timeout_seconds"] = extra.pop("stream_idle_timeout_seconds", None)
    # All built-in protocols consume this host-side option. Never forward
    # the budget as an extension field in the upstream request body.
    if "max_request_bytes" in extra:
        common["max_request_bytes"] = extra.pop("max_request_bytes")
    image_limits = {}
    if protocol in {BuiltinModelProtocol.OPENAI_CHAT_COMPLETIONS, BuiltinModelProtocol.OPENAI_RESPONSES}:
        image_limits = {
            key: extra.pop(key)
            for key in ("max_inline_images", "max_inline_image_bytes", "max_inline_image_edge")
            if key in extra
        }
    if protocol == BuiltinModelProtocol.OPENAI_CHAT_COMPLETIONS:
        maximum_field = str(
            extra.pop(
                "max_output_tokens_field",
                "auto",
            )
        )
        if maximum_field not in {"auto", "max_tokens", "max_completion_tokens"}:
            raise ValueError(
                "max_output_tokens_field must be auto, max_tokens, or "
                "max_completion_tokens"
            )
        config = OpenAIChatCompletionsConfig(
            **common,
            **image_limits,
            reasoning_effort=route.request.reasoning_effort,
            max_output_tokens_field=cast(Literal["auto", "max_tokens", "max_completion_tokens"], maximum_field),
            reasoning_parameter_fallback=bool(
                extra.pop("reasoning_parameter_fallback", False)
            ),
            video_url_format=extra.pop("video_url_format", "video_url"),
            video_storage=video_storage,
            max_inline_videos=extra.pop("max_inline_videos", 10),
            extra_body=extra,
        )
        if capability_profile is not None:
            config = implementation.apply_capability_profile(config, capability_profile)
        return OpenAIChatCompletionsModelProvider(config, credential, client=client)
    if protocol == BuiltinModelProtocol.OPENAI_RESPONSES:
        config = OpenAIResponsesConfig(
            **common,
            **image_limits,
            reasoning_effort=route.request.reasoning_effort,
            store=bool(extra.pop("store", False)),
            managed_sessions_at_tail=extra.pop("managed_sessions_at_tail", True),
            video_execution=extra.pop("video_execution", "server"),
            **{
                key: extra.pop(key)
                for key in ("max_video_rounds", "max_video_frames", "max_video_frame_bytes")
                if key in extra
            },
            reasoning_parameter_fallback=bool(
                extra.pop("reasoning_parameter_fallback", False)
            ),
            extra_body=extra,
        )
        if capability_profile is not None:
            config = implementation.apply_capability_profile(config, capability_profile)
        return OpenAIResponsesModelProvider(config, credential, client=client)
    if protocol == BuiltinModelProtocol.GEMINI_GENERATE_CONTENT:
        config = GeminiGenerateContentConfig(
            **common,
            reasoning_effort=route.request.reasoning_effort,
            thinking_control=extra.pop("thinking_control", "auto"),
            thinking_budget=extra.pop("thinking_budget", None),
            include_thoughts=extra.pop("include_thoughts", True),
            max_inline_videos=extra.pop("max_inline_videos", 10),
            video_storage=video_storage,
            extra_body=extra,
        )
        if capability_profile is not None:
            config = implementation.apply_capability_profile(config, capability_profile)
        return GeminiGenerateContentModelProvider(config, credential, client=client)
    config = AnthropicMessagesConfig(
        **common,
        reasoning_effort=route.request.reasoning_effort,
        anthropic_version=str(extra.pop("anthropic_version", "2023-06-01")),
        prompt_cache=extra.pop("prompt_cache", True),
        automatic_prompt_cache=extra.pop("automatic_prompt_cache", True),
        max_inline_images=extra.pop("max_inline_images", 20),
        max_inline_image_bytes=extra.pop("max_inline_image_bytes", 10_000_000),
        max_inline_image_edge=extra.pop("max_inline_image_edge", 8_000),
        extra_headers=dict(extra.pop("extra_headers", {})),
        extra_body=extra,
    )
    if capability_profile is not None:
        config = implementation.apply_capability_profile(config, capability_profile)
    return AnthropicMessagesModelProvider(config, credential, client=client)
