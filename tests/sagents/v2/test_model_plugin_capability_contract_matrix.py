from __future__ import annotations

from tests.sagents.v2.model_fixture import FULL_MODEL_CAPABILITIES as CAPABILITIES

import pytest

from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.items import AudioBlock, FileBlock, ImageBlock, TextBlock
from sagents.v2.model import (
    AnthropicMessagesConfig,
    AnthropicMessagesModelProvider,
    GeminiGenerateContentConfig,
    GeminiGenerateContentModelProvider,
    ModelCapabilityProbeOutcome,
    ModelCapabilityProbeRequest,
    ModelCapabilityProbeStatus,
    ModelCapabilityProfile,
    ModelEventKind,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
    OpenAIChatCompletionsConfig,
    OpenAIChatCompletionsModelProvider,
    OpenAIResponsesConfig,
    OpenAIResponsesModelProvider,
)
from sagents.v2.model.protocols import (
    create_registered_model_provider,
    model_protocol_descriptors,
)
from sagents.v2.package.manifest.models import (
    ModelCapabilityDeclaration,
    ModelRequestDefaults,
    ModelRoute,
)


def _supported_outcomes():
    return tuple(
        ModelCapabilityProbeOutcome(
            name=name,
            status=ModelCapabilityProbeStatus.SUPPORTED,
            response="ok",
        )
        for name in (
            "connection",
            "multimodal",
            "structured_output",
            "json_object",
            "tool_calling",
            "reasoning_control",
        )
    )


class _SemanticProbeMixin:
    async def _stream(self, request):
        last_block = request.messages[-1].content[-1]
        if isinstance(last_block, (AudioBlock, FileBlock)):
            import base64

            payload = self.diagnostic_request(request)
            if isinstance(last_block, AudioBlock):
                expected_mime, answer, wire_type = "audio/wav", "Maple lantern.", "input_audio"
                assert base64.b64decode(last_block.uri.split(",", 1)[1]).startswith(b"RIFF")
            else:
                expected_mime, answer, wire_type = "video/mp4", "blue, yellow", "video_url"
                assert base64.b64decode(last_block.uri.split(",", 1)[1])[4:8] == b"ftyp"
            if "contents" in payload:
                media = payload["contents"][-1]["parts"][-1]["inlineData"]
                assert media["mimeType"] == expected_mime and media["data"]
            elif "input" in payload and isinstance(last_block, FileBlock):
                execution = self.config.video_execution
                ref = {"type": "input_video_reference", "execution": execution}
                if execution == "client":
                    ref["video_id"] = "clip_1"
                else:
                    ref["file_id"] = "<pending-upload-1>"
                assert payload["input"][-1]["content"][-1] == ref
                assert payload["tools"][-1] == {"type": "video_read", "execution": execution}
            elif "input" in payload:
                assert payload["input"][-1]["content"][-1] == {
                    "type": "input_audio", "audio_url": last_block.uri,
                }
            else:
                media = payload["messages"][-1]["content"][-1]
                assert media["type"] == wire_type
                assert media[wire_type]
            response = ModelResponse(
                response_id="response_media", text=answer, finish_reason="stop",
            )
        elif "multimodal" in request.request_id:
            if (
                hasattr(getattr(self, 'config'), "image_detail_mode")
                and getattr(self, 'config').image_detail_mode == "include"
            ):
                raise SageV2Error(
                    RuntimeErrorInfo(
                        code="model.provider_permanent",
                        category=ErrorCategory.PROVIDER_PERMANENT,
                        message="image_url.detail is not accepted",
                        provider_code="400",
                    )
                )
            response = ModelResponse(
                response_id="response_image",
                text="red",
                finish_reason="stop",
            )
        elif "structured" in request.request_id or "json_object" in request.request_id:
            response = ModelResponse(
                response_id="response_json",
                text='{"ok":true}',
                finish_reason="stop",
            )
        elif "tool" in request.request_id:
            response = ModelResponse(
                response_id="response_tool",
                tool_calls=(
                    ModelToolCall(
                        tool_call_id="call_probe",
                        name="sage_capability_probe",
                        arguments={"value": "OK"},
                    ),
                ),
                finish_reason="tool_calls",
            )
        else:
            reasoning_effort = getattr(getattr(self, 'config'), "reasoning_effort", None)
            response = ModelResponse(
                response_id="response_text",
                text="323" if reasoning_effort else "OK",
                reasoning="checked" if reasoning_effort else "",
                finish_reason="stop",
            )
        yield ModelStreamEvent(kind=ModelEventKind.COMPLETED, response=response)


class _ChatProbeProvider(_SemanticProbeMixin, OpenAIChatCompletionsModelProvider):
    pass


class _ResponsesProbeProvider(_SemanticProbeMixin, OpenAIResponsesModelProvider):
    pass


class _AnthropicProbeProvider(_SemanticProbeMixin, AnthropicMessagesModelProvider):
    pass


class _GeminiProbeProvider(_SemanticProbeMixin, GeminiGenerateContentModelProvider):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "protocol", "plugin_id"),
    [
        (
            _GeminiProbeProvider(
                GeminiGenerateContentConfig(
                    model="gemini-3-test",
                    capabilities=CAPABILITIES,
                    default_max_output_tokens=128,
                ),
                client=object(),
            ),
            "gemini-generate-content",
            "sage.model.gemini-generate-content",
        ),
        (
            _ChatProbeProvider(
                OpenAIChatCompletionsConfig(
                    model="DeepSeek-V4-Flash-Vision-Exp",
                    base_url="https://example.invalid/v1",
                    capabilities=CAPABILITIES,
                    default_max_output_tokens=128,
                ),
                client=object(),
            ),
            "openai-chat-completions",
            "sage.model.openai-chat-completions",
        ),
        (
            _ResponsesProbeProvider(
                OpenAIResponsesConfig(
                    model="gpt-test",
                    capabilities=CAPABILITIES,
                    default_max_output_tokens=128,
                ),
                client=object(),
            ),
            "openai-responses",
            "sage.model.openai-responses",
        ),
        (
            _ResponsesProbeProvider(
                OpenAIResponsesConfig(
                    model="client-video-test",
                    video_execution="client",
                    capabilities=CAPABILITIES,
                    default_max_output_tokens=128,
                ),
                client=object(),
            ),
            "openai-responses",
            "sage.model.openai-responses",
        ),
        (
            _AnthropicProbeProvider(
                AnthropicMessagesConfig(
                    model="claude-test",
                    capabilities=CAPABILITIES,
                    default_max_output_tokens=128,
                ),
                client=object(),
            ),
            "anthropic-messages",
            "sage.model.anthropic-messages",
        ),
    ],
)
async def test_every_builtin_model_plugin_returns_owned_versioned_profile(
    provider, protocol, plugin_id
):
    profile = await provider.probe_capabilities(
        ModelCapabilityProbeRequest(
            model_binding="primary",
            route_fingerprint="sha256:route",
            max_output_tokens=128,
            reasoning_efforts=("low",),
        )
    )

    assert profile.schema_version == 1
    assert profile.plugin_id == plugin_id
    assert profile.plugin_version == provider.plugin_version
    assert profile.protocol == protocol
    for modality in ("audio_input", "video_input"):
        outcome = profile.outcome(modality)
        if protocol in {"gemini-generate-content", "openai-chat-completions", "openai-responses"}:
            assert outcome.status == ModelCapabilityProbeStatus.SUPPORTED
        else:
            assert outcome.status == ModelCapabilityProbeStatus.SKIPPED
    assert profile.route_fingerprint == "sha256:route"
    assert profile.supports("connection") is True
    assert profile.supports("multimodal") is True
    assert profile.invocation_strategy["supported_reasoning_efforts"] == ["low"]

    if protocol == "openai-chat-completions":
        assert profile.invocation_strategy["image_transport"] == "data_uri"
        assert profile.invocation_strategy["image_detail_mode"] == "omit"
        assert "responses" not in profile.invocation_strategy


def test_every_builtin_protocol_advertises_the_probe_contract_version():
    descriptors = model_protocol_descriptors()

    assert len(descriptors) == 4
    assert all("multimodal" in value.capabilities for value in descriptors)
    assert {
        value.plugin_id for value in descriptors
    } == {
        "sage.model.openai-chat-completions",
        "sage.model.openai-responses",
        "sage.model.anthropic-messages",
        "sage.model.gemini-generate-content",
    }


@pytest.mark.parametrize(
    "provider",
    [
        OpenAIResponsesModelProvider(
            OpenAIResponsesConfig(
                model="gpt-test",
                capabilities=CAPABILITIES,
                extra_body={"input": "shadow-input"},
            ),
            client=object(),
        ),
        AnthropicMessagesModelProvider(
            AnthropicMessagesConfig(
                model="claude-test",
                capabilities=CAPABILITIES,
                extra_body={"messages": []},
            ),
            client=object(),
        ),
    ],
)
def test_provider_extra_body_cannot_override_host_owned_fields(provider):
    request = ModelRequest(
        request_id="request_1",
        run_id="run_1",
        model_binding="primary",
        messages=(ModelMessage(role="user", content=(TextBlock(text="hello"),)),),
    )

    with pytest.raises(SageV2Error) as conflict:
        provider.diagnostic_request(request)

    assert conflict.value.info.code == "model.extra_body_conflict"
    assert conflict.value.info.metadata["side_effect_state"] == "not_applied"


def test_chat_plugin_reuses_its_recorded_image_and_token_dialect():
    profile = ModelCapabilityProfile(
        plugin_id="sage.model.openai-chat-completions",
        plugin_version="3.0.0",
        protocol="openai-chat-completions",
        route_fingerprint="sha256:route",
        effective_max_output_tokens=512,
        outcomes=_supported_outcomes(),
        invocation_strategy={
            "max_output_tokens_field": "max_completion_tokens",
            "image_detail_mode": "omit",
        },
    )
    provider = create_registered_model_provider(
        ModelRoute(
            provider="openai-chat-completions",
            model="DeepSeek-V4-Flash-Vision-Exp",
            request=ModelRequestDefaults(max_output_tokens=8_192),
            capability_profile=profile,
        ),
        client=object(),
    )

    assert getattr(provider, 'config').default_max_output_tokens == 512
    assert getattr(provider, 'config').max_output_tokens_field == "max_completion_tokens"
    assert getattr(provider, 'config').image_detail_mode == "omit"
    payload = getattr(provider, 'diagnostic_request')(
        ModelRequest(
            request_id="request_1",
            run_id="run_1",
            model_binding="primary",
            messages=(
                ModelMessage(
                    role="user",
                    content=(
                        TextBlock(text="inspect"),
                        ImageBlock(
                            uri="data:image/png;base64,AA==",
                            mime_type="image/png",
                        ),
                    ),
                ),
            ),
        )
    )
    assert "input" not in payload
    assert payload["messages"][0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,AA=="},
    }
    assert payload["max_completion_tokens"] == 512


def test_profile_from_another_protocol_is_rejected_instead_of_falling_back():
    profile = ModelCapabilityProfile(
        plugin_id="sage.model.openai-responses",
        plugin_version="3.0.0",
        protocol="openai-responses",
        route_fingerprint="sha256:route",
        effective_max_output_tokens=512,
        outcomes=_supported_outcomes(),
    )

    with pytest.raises(ValueError, match="protocol does not match"):
        create_registered_model_provider(
            ModelRoute(
                provider="openai-chat-completions",
                model="DeepSeek-V4-Flash-Vision-Exp",
                capability_profile=profile,
            ),
            client=object(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(('provider_type', 'config_type'), [
    (_ChatProbeProvider, OpenAIChatCompletionsConfig),
    (_ResponsesProbeProvider, OpenAIResponsesConfig),
    (_AnthropicProbeProvider, AnthropicMessagesConfig),
    (_GeminiProbeProvider, GeminiGenerateContentConfig),
])
async def test_probes_bypass_unverified_declarations_without_widening_runtime(provider_type, config_type):
    denied = CAPABILITIES.model_copy(update={
        'supports_tools': False, 'supports_parallel_tool_calls': False,
        'supports_reasoning': False, 'supports_multimodal_input': False,
        'supports_structured_output': False,
    })
    class GuardedProvider(provider_type):
        async def _stream(self, request):
            if 'connection' not in request.request_id:
                assert self.config.capabilities.supports_tools
                assert self.config.capabilities.supports_multimodal_input
                assert self.config.capabilities.supports_structured_output
            async for event in super()._stream(request):
                yield event
    provider = GuardedProvider(config_type(model='test', base_url='https://example.invalid/v1', capabilities=denied, default_max_output_tokens=128), client=object())
    profile = await provider.probe_capabilities(ModelCapabilityProbeRequest(
        model_binding='primary', route_fingerprint='test', max_output_tokens=128,
        reasoning_efforts=('low',),
    ))
    assert profile.supports('multimodal')
    assert profile.supports('tool_calling')
    assert profile.supports('structured_output')
    assert provider.config.capabilities == denied
    assert (await provider.capabilities('primary')).supports_tools is False


@pytest.mark.asyncio
async def test_media_profile_uses_verified_values_only_when_unspecified():
    outcomes = (
        *_supported_outcomes(),
        ModelCapabilityProbeOutcome(name="audio_input", status=ModelCapabilityProbeStatus.SUPPORTED),
        ModelCapabilityProbeOutcome(name="video_input", status=ModelCapabilityProbeStatus.UNSUPPORTED),
    )
    legacy = ModelCapabilityProfile(
        plugin_id=OpenAIChatCompletionsModelProvider.plugin_id,
        plugin_version=OpenAIChatCompletionsModelProvider.plugin_version,
        protocol="openai-chat-completions",
        route_fingerprint="fingerprint",
        effective_max_output_tokens=128,
        outcomes=_supported_outcomes(),
    )
    assert legacy.media_support("audio_input") is None
    profile = ModelCapabilityProfile.model_validate(
        legacy.model_copy(update={"outcomes": outcomes}).model_dump(mode="json")
    )
    route = ModelRoute(
        provider="openai-chat-completions", model="test",
        capabilities=ModelCapabilityDeclaration(multimodal=False),
        capability_profile=profile,
    )
    capabilities = await create_registered_model_provider(
        route, client=object()
    ).capabilities("primary")
    assert capabilities.supports_multimodal_input is False
    assert capabilities.supports_audio_input is True
    assert capabilities.supports_video_input is False
    explicit = route.model_copy(update={"capabilities": (
        ModelCapabilityDeclaration(audio_input=False, video_input=True)
    )})
    capabilities = await create_registered_model_provider(
        explicit, client=object()
    ).capabilities("primary")
    assert capabilities.supports_audio_input is False
    assert capabilities.supports_video_input is True


@pytest.mark.asyncio
async def test_settings_probe_skips_hosted_video():
    from sagents.v2.runtime.artifact.video_storage import S3VideoStorageConfig

    provider = _GeminiProbeProvider(
        GeminiGenerateContentConfig(
            model="gemini-test", capabilities=CAPABILITIES,
            video_storage=S3VideoStorageConfig(bucket="private-probe-test"),
        ),
        client=object(),
    )
    profile = await provider.probe_capabilities(ModelCapabilityProbeRequest(
        model_binding="primary", route_fingerprint="hosted-route",
        reasoning_efforts=(),
    ))
    assert profile.media_support("audio_input") is True
    assert profile.media_support("video_input") is None
    video = profile.outcome("video_input")
    assert video.status == ModelCapabilityProbeStatus.SKIPPED
    assert video.metadata["reason"] == "video_storage_requires_session"
