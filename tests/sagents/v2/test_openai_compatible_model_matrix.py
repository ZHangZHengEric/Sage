from __future__ import annotations

from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.model.contracts import ModelResponse

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from sagents.v2.model import (
    ModelCapabilities,
    ModelCapabilityProbeRequest,
    ModelEventKind,
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
    OpenAICompatibleConfig,
    OpenAICompatibleModelProvider,
    OpenAIChatCompletionsConfig,
    OpenAIChatCompletionsModelProvider,
)
from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.contracts.items import JsonBlock, TextBlock
from sagents.v2.contracts.provider_state import make_provider_state
from sagents.v2.runtime.credentials import CredentialMaterial
from sagents.v2.model.protocols import create_registered_model_provider
from sagents.v2.model.plugins._shared.image_limits import openai_request_bytes
from sagents.v2.model.wire_diagnostics import WireCapture, wire_capture, wire_request_observer
from sagents.v2.package.manifest.models import ModelRoute


CAPABILITIES = ModelCapabilities(
    supports_streaming=True,
    supports_tools=True,
    supports_parallel_tool_calls=True,
    supports_reasoning=True,
    supports_multimodal_input=False,
    supports_structured_output=True,
    max_input_tokens=128_000,
    max_output_tokens=8_192,
)


class FakeStream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self.chunks:
            yield chunk

    async def close(self):
        self.closed = True


class FakeCompletions:
    def __init__(self, *, stream=None, error=None):
        self.stream = stream
        self.error = error
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.stream


class SequencedCompletions:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeClient:
    def __init__(self, completions):
        self.chat = SimpleNamespace(completions=completions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema_supported", "object_text", "selected_format"),
    [
        (True, '{"ok":true}', "json_schema"),
        (True, None, "json_schema"),
        (False, '{"ok":true}', "json_object"),
        (False, None, None),
        (False, "not JSON", None),
        (False, "[]", None),
    ],
)
async def test_chat_probe_selects_and_reuses_the_verified_json_dialect(
    schema_supported, object_text, selected_format
):
    class DialectCompletions:
        def __init__(self):
            self.calls = []

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            format_type = kwargs.get("response_format", {}).get("type")
            if (format_type == "json_schema" and not schema_supported) or (
                format_type == "json_object" and object_text is None
            ):
                error = RuntimeError(f"unsupported response_format: {format_type}")
                setattr(error, 'status_code', 400)
                raise error
            text = object_text if format_type == "json_object" else '{"ok":true}'
            return FakeStream(
                [
                    {
                        "id": "response_probe",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": text},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ]
            )

    completions = DialectCompletions()
    client = FakeClient(completions)
    provider = OpenAIChatCompletionsModelProvider(
        OpenAIChatCompletionsConfig(
            base_url="https://gateway.invalid/v1",
            model="test",
            capabilities=CAPABILITIES,
            # A previous probe must not mask the raw json_schema probe.
            invocation_strategy={"structured_output_format": "json_object"},
        ),
        client=client,
    )
    profile = await provider.probe_capabilities(
        ModelCapabilityProbeRequest(
            model_binding="primary",
            route_fingerprint="sha256:route",
            reasoning_efforts=(),
        )
    )
    assert profile.supports("structured_output") is schema_supported
    assert profile.supports("json_object") is (object_text == '{"ok":true}')
    assert profile.invocation_strategy["structured_output_format"] == selected_format
    assert {"json_schema", "json_object"} <= {
        call.get("response_format", {}).get("type") for call in completions.calls
    }
    if selected_format is None:
        return

    restored = create_registered_model_provider(
        ModelRoute(
            provider="openai-chat-completions",
            model="test",
            capability_profile=profile,
        ),
        client=client,
    )
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }
    schema_request = ModelRequest(
        request_id="request_schema",
        run_id="run_1",
        model_binding="primary",
        messages=(ModelMessage(role="user", content=(TextBlock(text="hi"),)),),
        response_schema=schema,
    )
    payload = getattr(restored, 'diagnostic_request')(schema_request)
    assert payload["response_format"]["type"] == selected_format
    if selected_format == "json_object":
        assert payload["response_format"] == {"type": "json_object"}
        assert '"answer"' in payload["messages"][0]["content"]
        assert len(schema_request.messages) == 1
    else:
        assert payload["response_format"]["json_schema"]["schema"] == schema
    explicit_object = getattr(restored, 'diagnostic_request')(
        schema_request.model_copy(update={"response_format": "json_object"})
    )
    assert explicit_object["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_openai_compatible_closes_only_the_client_it_constructed(monkeypatch):
    class ClosableClient(FakeClient):
        def __init__(self):
            super().__init__(FakeCompletions())
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1

    owned = ClosableClient()
    monkeypatch.setattr(
        "sagents.v2.model.plugins.openai_compatible.AsyncOpenAI",
        lambda **kwargs: owned,
    )
    credential = CredentialMaterial(
        credential_id="model", secret=SecretStr("secret"), source="test"
    )
    provider = OpenAICompatibleModelProvider(config(), credential)
    await provider.close()

    injected = ClosableClient()
    injected_provider = OpenAICompatibleModelProvider(config(), client=injected)
    await injected_provider.close()

    assert owned.close_calls == 1
    assert injected.close_calls == 0


def config(**changes):
    values: dict[str, Any] = {
        "base_url": "https://gateway.invalid/openai/v1",
        "model": "gpt-test",
        "capabilities": CAPABILITIES,
        "default_max_output_tokens": 512,
        "reasoning_effort": "high",
    }
    values.update(changes)
    return OpenAICompatibleConfig(**values)


def request(**changes):
    values: dict[str, Any] = {
        "request_id": "request_1",
        "run_id": "run_1",
        "model_binding": "primary",
        "messages": (
            ModelMessage(role="system", content=(TextBlock(text="be exact"),)),
            ModelMessage(role="user", content=(JsonBlock(value={"q": "hi"}),)),
            ModelMessage(
                role="assistant",
                tool_calls=(
                    ModelToolCall(
                        tool_call_id="call_old",
                        name="lookup",
                        arguments={"q": "old"},
                    ),
                ),
            ),
            ModelMessage(
                role="tool",
                tool_call_id="call_old",
                content=(TextBlock(text="old result"),),
            ),
        ),
        "tools": (
            ModelToolDefinition(
                name="lookup",
                description="look up a value",
                input_schema={"type": "object"},
            ),
        ),
    }
    values.update(changes)
    return ModelRequest(**values)


def chunk(
    *,
    content=None,
    reasoning=None,
    reasoning_details=None,
    tool_calls=(),
    finish=None,
    usage=None,
):
    delta_values: dict[str, Any] = {
        "content": content,
        "reasoning_content": reasoning,
        "tool_calls": tool_calls,
    }
    if reasoning_details is not None:
        delta_values["reasoning_details"] = reasoning_details
    delta = SimpleNamespace(**delta_values)
    return SimpleNamespace(
        id="response_1",
        choices=(SimpleNamespace(delta=delta, finish_reason=finish),),
        usage=usage,
    )


def tool_delta(index, *, call_id=None, name=None, arguments=None):
    return SimpleNamespace(
        index=index,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


@pytest.mark.asyncio
async def test_stream_normalizes_reasoning_text_tool_fragments_usage_and_closes():
    usage = SimpleNamespace(
        prompt_tokens=11,
        completion_tokens=7,
        prompt_tokens_details=SimpleNamespace(cached_tokens=3),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=2),
    )
    stream = FakeStream(
        (
            chunk(reasoning="think ", content="answer "),
            chunk(
                tool_calls=(
                    tool_delta(0, call_id="call_", name="look", arguments='{"q":'),
                    tool_delta(1, call_id="call_2", name="second", arguments="{}"),
                )
            ),
            chunk(
                content="now",
                tool_calls=(tool_delta(0, call_id="1", name="up", arguments='"x"}'),),
                finish="tool_calls",
                usage=usage,
            ),
        )
    )
    completions = FakeCompletions(stream=stream)
    provider = OpenAICompatibleModelProvider(config(), client=FakeClient(completions))

    events = [
        event
        async for event in provider.stream(
            request(tool_choice="required", response_format="json_object")
        )
    ]

    assert [event.kind for event in events] == [
        ModelEventKind.REASONING_DELTA,
        ModelEventKind.TEXT_DELTA,
        ModelEventKind.TEXT_DELTA,
        ModelEventKind.COMPLETED,
    ]
    response = events[-1].response
    assert response is not None
    assert response.text == "answer now"
    assert response.reasoning == "think"
    assert response.finish_reason == "tool_calls"
    assert response.tool_calls == (
        ModelToolCall(tool_call_id="call_1", name="lookup", arguments={"q": "x"}),
        ModelToolCall(tool_call_id="call_2", name="second", arguments={}),
    )
    assert response.usage.input_tokens == 11
    assert response.usage.cached_input_tokens == 3
    assert response.usage.reasoning_tokens == 2
    assert response.usage.reported is True
    assert stream.closed is True

    outgoing = completions.calls[0]
    assert outgoing["stream_options"] == {"include_usage": True}
    assert outgoing["tool_choice"] == "required"
    assert outgoing["response_format"] == {"type": "json_object"}
    assert outgoing["max_tokens"] == 512
    assert outgoing["extra_body"] == {"reasoning_effort": "high"}
    assert (
        outgoing["messages"][2]["tool_calls"][0]["function"]["arguments"]
        == '{"q":"old"}'
    )
    assert outgoing["messages"][3]["tool_call_id"] == "call_old"


@pytest.mark.asyncio
async def test_stream_normalizes_cumulative_tool_call_snapshots():
    stream = FakeStream(
        (
            chunk(
                tool_calls=(
                    tool_delta(0, call_id="call_", name="look", arguments='{"q":'),
                )
            ),
            chunk(
                tool_calls=(
                    tool_delta(
                        0,
                        call_id="call_1",
                        name="lookup",
                        arguments='{"q":"x"}',
                    ),
                ),
                finish="tool_calls",
            ),
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]

    response = events[-1].response
    assert response is not None
    assert response.tool_calls == (
        ModelToolCall(tool_call_id="call_1", name="lookup", arguments={"q": "x"}),
    )


def test_extra_body_cannot_override_host_owned_request_fields():
    provider = OpenAICompatibleModelProvider(
        config(extra_body={"model": "shadow-model"}),
        client=FakeClient(FakeCompletions()),
    )

    with pytest.raises(SageV2Error) as conflict:
        provider.diagnostic_request(request())

    assert conflict.value.info.code == "model.extra_body_conflict"
    assert conflict.value.info.metadata["fields"] == ["model"]


@pytest.mark.asyncio
async def test_stream_normalizes_responses_style_usage_from_chat_gateway():
    raw_usage = {
        "input_tokens": 10,
        "output_tokens": 5,
        "cached_input_tokens": 2,
        "cache_write_tokens": 1,
    }
    stream = FakeStream(
        (
            chunk(content="answer", finish="stop"),
            {"id": "response_1", "choices": [], "usage": raw_usage},
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]

    response = events[-1].response
    assert response is not None
    assert response.usage.reported is True
    assert response.usage.input_tokens == 13
    assert response.usage.output_tokens == 5
    assert response.usage.cached_input_tokens == 2
    assert response.usage.provider_usage == raw_usage


@pytest.mark.asyncio
async def test_stream_marks_usage_unreported_when_gateway_omits_it():
    stream = FakeStream((chunk(content="answer", finish="stop"),))
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]

    response = events[-1].response
    assert response is not None
    assert response.usage.reported is False
    assert response.usage.provider_usage == {}
    assert response.usage.input_tokens == 0
    assert response.usage.output_tokens == 0


@pytest.mark.asyncio
async def test_reasoning_details_use_latest_snapshot_and_replay_after_tool_call():
    stream = FakeStream(
        (
            chunk(
                reasoning="think",
                reasoning_details=[{"type": "reasoning", "value": "first"}],
            ),
            chunk(
                reasoning="thinking",
                reasoning_details=[{"type": "reasoning", "value": "complete"}],
                tool_calls=(
                    tool_delta(0, call_id="call_1", name="lookup", arguments="{}"),
                ),
                finish="tool_calls",
            ),
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]
    response = events[-1].response

    assert response is not None
    assert response.reasoning == "thinking"
    assert [
        event.delta for event in events if event.kind == ModelEventKind.REASONING_DELTA
    ] == ["think", "ing"]
    assert response.provider_state == make_provider_state(
        "openai_compatible",
        {
            "reasoning_content": "thinking",
            "reasoning_details": [{"type": "reasoning", "value": "complete"}],
        },
    )
    replay = provider.diagnostic_request(
        request(
            messages=(
                ModelMessage(role="user", content=(TextBlock(text="go"),)),
                ModelMessage(
                    role="assistant",
                    tool_calls=response.tool_calls,
                    provider_state=response.provider_state,
                ),
                ModelMessage(
                    role="tool",
                    tool_call_id="call_1",
                    content=(TextBlock(text="result"),),
                ),
            )
        )
    )
    assert replay["messages"][1]["reasoning_content"] == "thinking"
    assert replay["messages"][1]["reasoning_details"] == [
        {"type": "reasoning", "value": "complete"}
    ]


@pytest.mark.asyncio
async def test_stream_accepts_common_nonstandard_text_and_reasoning_fields():
    stream = FakeStream(
        (
            {
                "id": "response_alt",
                "choices": ({"delta": {"thinking": "think "}, "finish_reason": None},),
            },
            {
                "id": "response_alt",
                "choices": ({"delta": {"text": "answer"}, "finish_reason": "stop"},),
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]

    assert [event.kind for event in events] == [
        ModelEventKind.REASONING_DELTA,
        ModelEventKind.TEXT_DELTA,
        ModelEventKind.COMPLETED,
    ]
    response = events[-1].response
    assert response is not None
    assert response.reasoning == "think"
    assert response.text == "answer"


@pytest.mark.asyncio
async def test_stream_accepts_structured_content_parts_from_compatible_gateway():
    stream = FakeStream(
        (
            {
                "id": "response_parts",
                "choices": (
                    {
                        "delta": {
                            "reasoning_content": [
                                {"type": "reasoning_text", "text": "think "}
                            ],
                            "content": [{"type": "text", "text": "answer"}],
                        },
                        "finish_reason": "stop",
                    },
                ),
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]

    response = events[-1].response
    assert response is not None
    assert response.reasoning == "think"
    assert response.text == "answer"


@pytest.mark.asyncio
async def test_stream_recovers_final_message_content_from_nonstandard_chunk():
    stream = FakeStream(
        (
            {
                "id": "response_message",
                "choices": (
                    {
                        "message": {"content": '{"decision":"completed"}'},
                        "finish_reason": "stop",
                    },
                ),
                "usage": {"prompt_tokens": 5, "completion_tokens": 4},
            },
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]

    response = events[-1].response
    assert response is not None
    assert response.text == '{"decision":"completed"}'


@pytest.mark.asyncio
async def test_output_tokens_without_semantic_fields_are_a_provider_error():
    usage = SimpleNamespace(
        prompt_tokens=10,
        completion_tokens=43,
        prompt_tokens_details=None,
        completion_tokens_details=None,
    )
    stream = FakeStream((chunk(finish="stop", usage=usage),))
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    events = [event async for event in provider.stream(request())]
    response = events[-1].response
    assert response.termination.value == "empty"
    assert response.usage.output_tokens == 43
    from sagents.v2.model.recovery_policy import checked_response
    with pytest.raises(SageV2Error) as caught:
        checked_response(response)
    assert caught.value.info.code == "model.empty_semantic_response"
    assert caught.value.info.category == ErrorCategory.VALIDATION
    assert stream.closed is True


@pytest.mark.asyncio
async def test_binding_controls_completion_token_field_and_structured_output():
    stream = FakeStream((chunk(content="{}", finish="stop"),))
    completions = FakeCompletions(stream=stream)
    provider = OpenAICompatibleModelProvider(
        config(max_output_tokens_field="max_completion_tokens"),
        client=FakeClient(completions),
    )
    schema = {"type": "object", "additionalProperties": False}
    _ = [
        event
        async for event in provider.stream(
            request(max_output_tokens=33, response_schema=schema)
        )
    ]
    outgoing = completions.calls[0]
    assert "max_tokens" not in outgoing
    assert outgoing["max_completion_tokens"] == 33
    assert outgoing["response_format"]["json_schema"]["schema"] == schema


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "initial", "alternate"),
    [
        ("third-party-model", "max_tokens", "max_completion_tokens"),
        ("gpt-5-compatible", "max_completion_tokens", "max_tokens"),
    ],
)
async def test_auto_token_field_negotiates_once_and_learns_route(
    model, initial, alternate, monkeypatch
):
    error = RuntimeError("Provider rejected the request")
    setattr(error, 'status_code', 422)
    completions = SequencedCompletions(
        [
            error,
            FakeStream((chunk(content="first", finish="stop"),)),
            FakeStream((chunk(content="second", finish="stop"),)),
        ]
    )
    provider = OpenAICompatibleModelProvider(
        config(
            model=model,
            reasoning_effort=None,
            max_output_tokens_field="auto",
        ),
        client=FakeClient(completions),
    )

    from sagents.v2.model.middleware.recording import RecordingModelProvider
    from sagents.v2.runtime.observability.plugins.diagnostic_noop import NoopDiagnosticSink

    builds = 0
    build = provider.diagnostic_request

    def counted(request):
        nonlocal builds
        builds += 1
        return build(request)

    monkeypatch.setattr(provider, "diagnostic_request", counted)
    sent = []

    class Diagnostics(NoopDiagnosticSink):
        async def begin_model_request(self, **kwargs):
            sent.append(kwargs["wire_request"])

    async def session_id(_):
        return "session"

    recording = RecordingModelProvider(provider, sink=Diagnostics(), session_id_resolver=session_id)
    first_events = [event async for event in recording.stream(request())]
    second_events = [event async for event in recording.stream(request())]
    assert builds == 2
    assert sent == [completions.calls[1], completions.calls[2]]

    assert completions.calls[0][initial] == 512
    assert alternate not in completions.calls[0]
    assert completions.calls[1][alternate] == 512
    assert initial not in completions.calls[1]
    assert completions.calls[2][alternate] == 512
    assert initial not in completions.calls[2]
    first_response = first_events[-1].response
    second_response = second_events[-1].response
    assert first_response is not None
    assert second_response is not None
    assert first_response.provider_metadata["compatibility_fallback"] == {
        "kind": "output_token_field_switched",
        "from": initial,
        "to": alternate,
        "provider_status": 422,
    }
    assert "compatibility_fallback" not in second_response.provider_metadata
    assert provider.diagnostic_request(request())[alternate] == 512


@pytest.mark.asyncio
async def test_explicit_token_field_does_not_negotiate():
    error = RuntimeError("Provider rejected the request")
    setattr(error, 'status_code', 422)
    completions = FakeCompletions(error=error)
    provider = OpenAICompatibleModelProvider(
        config(
            reasoning_effort=None,
            max_output_tokens_field="max_tokens",
        ),
        client=FakeClient(completions),
    )

    with pytest.raises(SageV2Error):
        _ = [event async for event in provider.stream(request())]

    assert len(completions.calls) == 1
    assert completions.calls[0]["max_tokens"] == 512


@pytest.mark.asyncio
async def test_legacy_tool_strict_and_returns_fields_are_forwarded_exactly():
    stream = FakeStream((chunk(content="done", finish="stop"),))
    completions = FakeCompletions(stream=stream)
    provider = OpenAICompatibleModelProvider(config(), client=FakeClient(completions))
    output_schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
    }
    legacy_tool = ModelToolDefinition(
        name="legacy_tool",
        description="legacy description",
        input_schema={"type": "object", "additionalProperties": False},
        strict=False,
        output_schema=output_schema,
    )

    _ = [event async for event in provider.stream(request(tools=(legacy_tool,)))]

    function = completions.calls[0]["tools"][0]["function"]
    assert function == {
        "name": "legacy_tool",
        "description": "legacy description",
        "parameters": {"type": "object", "additionalProperties": False},
        "strict": False,
        "returns": output_schema,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ("{", "model.tool_arguments_invalid_json"),
        ("[]", "model.tool_arguments_not_object"),
    ],
)
async def test_invalid_tool_arguments_are_typed_and_stream_is_closed(arguments, code):
    stream = FakeStream(
        (
            chunk(
                tool_calls=(
                    tool_delta(0, call_id="call_1", name="lookup", arguments=arguments),
                ),
                finish="tool_calls",
            ),
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )
    with pytest.raises(SageV2Error) as caught:
        _ = [event async for event in provider.stream(request())]
    assert caught.value.info.code == code
    assert stream.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "category", "retryable"),
    [
        (429, ErrorCategory.PROVIDER_TRANSIENT, True),
        (503, ErrorCategory.PROVIDER_TRANSIENT, True),
        (400, ErrorCategory.PROVIDER_PERMANENT, False),
        (None, ErrorCategory.PROVIDER_PERMANENT, False),
    ],
)
async def test_provider_error_matrix(status, category, retryable):
    error = RuntimeError("credential must never be echoed")
    setattr(error, 'status_code', status)
    completions = FakeCompletions(error=error)
    provider = OpenAICompatibleModelProvider(config(), client=FakeClient(completions))
    with pytest.raises(SageV2Error) as caught:
        _ = [event async for event in provider.stream(request())]
    assert caught.value.info.category == category
    assert caught.value.info.retryable is retryable
    assert len(completions.calls) == 1


@pytest.mark.asyncio
async def test_chat_compatible_rejects_stream_without_finish_reason():
    stream = FakeStream((chunk(content="partial", usage=SimpleNamespace(prompt_tokens=9, completion_tokens=2)),))
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )

    with pytest.raises(SageV2Error) as caught:
        _ = [event async for event in provider.stream(request())]

    assert caught.value.info.code == "model.stream_incomplete"
    assert caught.value.info.retryable is True
    assert stream.closed is True
    failure = caught.value.info.metadata["model_failure"]
    assert failure["usage"]["input_tokens"] == 9
    assert failure["usage"]["output_tokens"] == 2
    assert failure["has_text"] is True
    assert failure["terminal_received"] is False


@pytest.mark.asyncio
async def test_reasoning_control_422_retries_once_without_controls_and_learns_route():
    error = RuntimeError("reasoning_effort is unsupported by this deployment")
    setattr(error, 'status_code', 422)
    completions = SequencedCompletions(
        [error, FakeStream((chunk(content="done", finish="stop"),))]
    )
    provider = OpenAICompatibleModelProvider(
        config(
            reasoning_effort="minimal",
            reasoning_parameter_fallback=True,
        ),
        client=FakeClient(completions),
    )

    model_request = request()
    captured = WireCapture()
    observed_requests = []

    async def observe(payload, **_):
        observed_requests.append(payload)

    capture_token = wire_capture.set(captured)
    observer_token = wire_request_observer.set(observe)
    try:
        events = [event async for event in provider.stream(model_request)]
    finally:
        wire_request_observer.reset(observer_token)
        wire_capture.reset(capture_token)

    assert len(completions.calls) == 2
    assert observed_requests == completions.calls
    assert [event for event in captured.events if event.get("diagnostic_event") == "request_attempt"] == [
        {
            "diagnostic_event": "request_attempt",
            "request_id": model_request.request_id,
            "request_bytes": openai_request_bytes(payload),
        }
        for payload in completions.calls
    ]
    assert completions.calls[0]["extra_body"] == {"reasoning_effort": "minimal"}
    assert "extra_body" not in completions.calls[1]
    response = events[-1].response
    assert response is not None
    assert response.provider_metadata["compatibility_fallback"] == {
        "kind": "reasoning_controls_omitted",
        "removed": ["reasoning_effort"],
        "provider_status": 422,
    }
    assert "extra_body" not in provider.diagnostic_request(request())


@pytest.mark.asyncio
async def test_422_without_reasoning_controls_is_not_retried():
    error = RuntimeError("response_format is unsupported")
    setattr(error, 'status_code', 422)
    completions = FakeCompletions(error=error)
    provider = OpenAICompatibleModelProvider(
        config(reasoning_effort=None), client=FakeClient(completions)
    )

    with pytest.raises(SageV2Error):
        _ = [event async for event in provider.stream(request())]

    assert len(completions.calls) == 1


@pytest.mark.asyncio
async def test_provider_context_overflow_has_a_distinct_retryable_code():
    error = RuntimeError(
        "context_length_exceeded: maximum context length is 128000 tokens"
    )
    setattr(error, 'status_code', 400)
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(error=error))
    )

    with pytest.raises(SageV2Error) as caught:
        _ = [event async for event in provider.stream(request())]

    assert caught.value.info.code == "model.context_window_exceeded"
    assert caught.value.info.category == ErrorCategory.VALIDATION
    assert caught.value.info.retryable is True
    assert caught.value.info.metadata["response_started"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("unsupported", ["tools", "structured_output", "output_budget"])
async def test_declared_capabilities_are_enforced_before_network_call(unsupported):
    capabilities = CAPABILITIES.model_copy(
        update={
            "supports_tools": unsupported != "tools",
            "supports_structured_output": unsupported != "structured_output",
            "max_output_tokens": 16 if unsupported == "output_budget" else 8_192,
        }
    )
    completions = FakeCompletions(stream=FakeStream((chunk(content="x"),)))
    provider = OpenAICompatibleModelProvider(
        config(capabilities=capabilities), client=FakeClient(completions)
    )
    changed: dict[str, Any] = {}
    if unsupported == "structured_output":
        changed["tools"] = ()
        changed["response_schema"] = {"type": "object"}
    elif unsupported == "output_budget":
        changed["tools"] = ()
        changed["max_output_tokens"] = 17
    with pytest.raises(SageV2Error) as caught:
        _ = [event async for event in provider.stream(request(**changed))]
    assert caught.value.info.code in {
        "model.capability_unsupported",
        "model.output_budget_exceeded",
    }
    assert completions.calls == []


def test_config_has_no_credential_field_and_mutable_defaults_are_isolated():
    first = config()
    second = config()
    first.extra_body["x"] = 1
    assert second.extra_body == {}
    assert "api_key" not in OpenAICompatibleConfig.model_fields


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ['{"value":"partial', '{"value":"complete"}'])
async def test_length_limited_tool_arguments_are_not_exposed_for_execution(arguments):
    stream = FakeStream(
        (
            chunk(
                tool_calls=(
                    tool_delta(
                        0, call_id="call_cut", name="lookup", arguments=arguments
                    ),
                ),
                finish="length",
            ),
        )
    )
    provider = OpenAICompatibleModelProvider(
        config(), client=FakeClient(FakeCompletions(stream=stream))
    )
    with pytest.raises(SageV2Error) as caught:
        _ = [event async for event in provider.stream(request())]
    error = caught.value.info
    assert error.code == "model.tool_arguments_truncated"
    assert error.category == ErrorCategory.VALIDATION
    assert error.metadata["tool_execution_started"] is False
    assert error.metadata["finish_reason"] == "length"
    assert stream.closed


@pytest.mark.asyncio
async def test_explicit_reasoning_history_rejection_negotiates_empty_host_history():
    error = RuntimeError(
        "The `reasoning_content` in the thinking mode must be passed back to the API."
    )
    setattr(error, 'status_code', 400)
    completions = SequencedCompletions(
        [
            error,
            FakeStream((chunk(content="ok", finish="stop"),)),
            FakeStream((chunk(content="again", finish="stop"),)),
        ]
    )
    provider = OpenAICompatibleModelProvider(config(), client=FakeClient(completions))
    messages = (
        ModelMessage(role="user", content=(TextBlock(text="go"),)),
        ModelMessage(
            role="assistant",
            tool_calls=(
                ModelToolCall(
                    tool_call_id="memory", name="search_memory", arguments={}
                ),
            ),
        ),
        ModelMessage(
            role="tool", tool_call_id="memory", content=(TextBlock(text="none"),)
        ),
        ModelMessage(
            role="assistant",
            content=(TextBlock(text="continue"),),
            provider_state=make_provider_state(
                "openai_compatible", {"reasoning_content": "real reasoning"}
            ),
        ),
    )
    events = [event async for event in provider.stream(request(messages=messages))]
    assert "reasoning_content" not in completions.calls[0]["messages"][1]
    assert completions.calls[1]["messages"][1]["reasoning_content"] == ""
    assert completions.calls[1]["messages"][3]["reasoning_content"] == "real reasoning"
    assert (
        cast('ModelResponse', events[-1].response).provider_metadata["compatibility_fallback"]["kind"]
        == "empty_reasoning_content_supplied"
    )
    _ = [event async for event in provider.stream(request(messages=messages))]
    assert len(completions.calls) == 3
    assert completions.calls[2]["messages"][1]["reasoning_content"] == ""


@pytest.mark.asyncio
async def test_reasoning_history_negotiation_is_bounded_and_does_not_apply_to_other_errors():
    for message in (
        "invalid tool arguments",
        "The reasoning_content must be passed back to the API.",
    ):
        error = RuntimeError(message)
        setattr(error, 'status_code', 400)
        completions = SequencedCompletions([error, error])
        provider = OpenAICompatibleModelProvider(
            config(), client=FakeClient(completions)
        )
        with pytest.raises(SageV2Error):
            _ = [
                event
                async for event in provider.stream(
                    request(
                        messages=(
                            ModelMessage(
                                role="assistant", content=(TextBlock(text="prior"),)
                            ),
                        )
                    )
                )
            ]
        assert len(completions.calls) == (2 if "reasoning_content" in message else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,expected,retryable",
    [
        ("context_length_exceeded", "model.context_window_exceeded", True),
        ("prompt_too_long", "model.context_window_exceeded", True),
        ("server_error", "model.provider_transient", True),
        ("invalid_api_key", "model.provider_permanent", False),
    ],
)
@pytest.mark.parametrize("partial", [False, True])
async def test_chat_structured_sse_failure_keeps_its_error_code(
    code, expected, retryable, partial
):
    chunks = []
    if partial:
        chunks.append({"choices": [{"delta": {"content": "partial"}}]})
    chunks.append({"error": {"code": code, "message": "provider rejected request"}})
    stream = FakeStream(chunks)
    completions = FakeCompletions(stream=stream)
    provider = OpenAICompatibleModelProvider(
        OpenAICompatibleConfig(
            base_url="https://example.invalid/v1",
            model="test",
            capabilities=CAPABILITIES,
        ),
        client=FakeClient(completions),
    )
    with pytest.raises(SageV2Error) as exc:
        _ = [
            event
            async for event in provider.stream(
                ModelRequest(
                    request_id="r",
                    run_id="run",
                    model_binding="primary",
                    messages=(
                        ModelMessage(role="user", content=(TextBlock(text="hello"),)),
                    ),
                )
            )
        ]
    assert exc.value.info.code == expected
    assert exc.value.info.retryable == retryable
    assert exc.value.info.metadata["response_started"] == partial
    assert stream.closed


@pytest.mark.parametrize('started,status,retryable', [(True, None, True), (True, 200, True),
    (False, None, True), (True, 400, False), (True, 401, False)])
def test_gateway_interrupted_response_retries_even_before_first_content(started, status, retryable):
    from sagents.v2.model.plugins._shared.wire import ProviderStreamFailure, provider_error
    error = ProviderStreamFailure('response stream could not be completed',
        code='invalid_provider_response', status_code=status)
    assert provider_error(error, response_started=started).info.retryable is retryable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "tool_progress",
        "reasoning_progress",
        "repeated_reasoning",
        "first_chunk",
        "mid_stream",
        "terminal_tail",
    ],
)
async def test_sse_idle_deadline_tracks_model_progress(case):
    import asyncio
    import json

    import httpx
    from openai import AsyncOpenAI

    idle_seconds = 0.15
    interval = 0.025
    model = "chat-test"
    base_url = "https://example.invalid/v1"
    received_body = {}

    def sse(delta, *, finish=None):
        value = {
            "id": "response_1",
            "model": model,
            "object": "chat.completion.chunk",
            "created": 1,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return b"data: " + json.dumps(value).encode() + b"\n\n"

    def tool_part(arguments, *, initial=False):
        return sse(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        **({"id": "call_1", "type": "function"} if initial else {}),
                        "function": {
                            **({"name": "lookup"} if initial else {}),
                            "arguments": arguments,
                        },
                    }
                ]
            }
        )

    def reasoning_snapshot(text):
        return [{"type": "reasoning.text", "text": text, "index": 0}]

    class StreamingBody(httpx.AsyncByteStream):
        heartbeat_count = 0
        closed = False

        async def __aiter__(self):
            yield sse({"role": "assistant"})
            if case == "terminal_tail":
                yield sse({"content": "done"}, finish="stop")
            elif case in {"reasoning_progress", "repeated_reasoning"}:
                yield sse({"reasoning_details": reasoning_snapshot("a")})
            elif case != "first_chunk":
                yield tool_part('{"q":', initial=True)
            if case == "tool_progress":
                for part in ('"', "a", "b", "c", "d", "e", "f", '"', "}"):
                    await asyncio.sleep(interval)
                    yield tool_part(part)
                yield sse({}, finish="tool_calls")
                yield b"data: [DONE]\n\n"
            elif case == "reasoning_progress":
                for length in range(2, 11):
                    await asyncio.sleep(interval)
                    yield sse({"reasoning_details": reasoning_snapshot("a" * length)})
                yield sse({"content": "done"}, finish="stop")
                yield b"data: [DONE]\n\n"
            else:
                for _ in range(30):
                    await asyncio.sleep(interval)
                    self.heartbeat_count += 1
                    yield b": keepalive\n\n"
                    if case in {"first_chunk", "mid_stream"}:
                        yield tool_part("")
                    yield sse(
                        {"content": "", "reasoning_content": "", "reasoning_details": []}
                    )
                    if case == "repeated_reasoning":
                        yield sse({"reasoning_details": reasoning_snapshot("a")})

        async def aclose(self):
            self.closed = True

    body = StreamingBody()

    def respond(request):
        received_body.update(json.loads(request.content))
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=body
        )

    route = ModelRoute.model_validate(
        {
            "provider": "openai-chat-completions",
            "model": model,
            "base_url": base_url,
            "request": {"extra": {"stream_idle_timeout_seconds": idle_seconds}},
        }
    )
    async with AsyncOpenAI(
        api_key="test",
        base_url=base_url,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        provider = create_registered_model_provider(route, client=client)
        events = []
        started_at = asyncio.get_running_loop().time()
        if case == "tool_progress":
            async for event in provider.stream(request()):
                events.append(event)
            assert asyncio.get_running_loop().time() - started_at > idle_seconds
            assert [event.kind for event in events] == [ModelEventKind.COMPLETED]
            response = events[0].response
            assert response is not None
            assert response.tool_calls == (
                ModelToolCall(
                    tool_call_id="call_1", name="lookup", arguments={"q": "abcdef"}
                ),
            )
        elif case in {"reasoning_progress", "terminal_tail"}:
            events = [event async for event in provider.stream(request())]
            assert events[-1].kind == ModelEventKind.COMPLETED
            response = events[-1].response
            assert response is not None
            assert response.text == "done"
            if case == "reasoning_progress":
                assert asyncio.get_running_loop().time() - started_at > idle_seconds
                assert response.provider_state == make_provider_state(
                    "openai_compatible",
                    {"reasoning_details": reasoning_snapshot("a" * 10)},
                )
            else:
                assert 0 < body.heartbeat_count < 30
        else:
            with pytest.raises(SageV2Error) as caught:
                async for event in provider.stream(request()):
                    events.append(event)
            info = caught.value.info
            assert info.code == "model.stream_idle_timeout"
            assert info.category == ErrorCategory.PROVIDER_TRANSIENT
            assert info.retryable and info.safe_to_resume
            assert info.metadata["stream_idle_phase"] == (
                "first_chunk" if case == "first_chunk" else "mid_stream"
            )
            failure = info.metadata["model_failure"]
            assert failure["kind"] == "stream"
            assert failure["response_started"] is (case != "first_chunk")
            assert failure["has_reasoning"] is (case == "repeated_reasoning")
            assert failure["has_tool_calls"] is (case == "mid_stream")
            assert 0 < body.heartbeat_count < 30
            assert events == []
    assert body.closed
    assert "stream_idle_timeout_seconds" not in received_body


async def test_tool_call_only_assistant_turn_encodes_content_as_empty_string():
    # Several OpenAI-compatible providers (for example Moonshot/Kimi behind
    # gateways) reject `"content": []` on assistant turns with
    # "content parts is empty". The wire-compatible encoding of "no content"
    # for a tool-call-only turn is an empty string.
    stream = FakeStream((chunk(content="ok", finish="stop"),))
    completions = FakeCompletions(stream=stream)
    provider = OpenAICompatibleModelProvider(config(), client=FakeClient(completions))

    events = [event async for event in provider.stream(request())]

    assert events[-1].kind == ModelEventKind.COMPLETED
    assistant_turn = completions.calls[0]["messages"][2]
    assert assistant_turn["role"] == "assistant"
    assert assistant_turn["content"] == ""
    assert assistant_turn["tool_calls"][0]["id"] == "call_old"


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy,expected", [
    ({"reasoning_disable_strategy": "thinking_type_disabled"}, {"thinking": {"type": "disabled"}}),
    ({"reasoning_disable_strategy": "enable_thinking_false"}, {"enable_thinking": False}),
    ({"reasoning_disable_strategy": "reasoning_effort_none"}, {"reasoning_effort": "none"}),
    ({"reasoning_behavior": "always", "supported_reasoning_efforts": ["high", "low"]},
     {"reasoning_effort": "low"}),
])
async def test_memory_query_uses_verified_control_at_chat_dispatch(strategy, expected):
    from sagents.v2.memory.plugins.recall_llm import LLMMemoryRecallQueryGenerator

    calls = FakeCompletions(stream=FakeStream([chunk(content='{"query":"Paris"}', finish="stop")]))
    provider = OpenAICompatibleModelProvider(
        config(default_max_output_tokens=25600, reasoning_effort="high",
               extra_body={"enable_thinking": True}, invocation_strategy=strategy),
        client=FakeClient(calls),
    )
    generator = LLMMemoryRecallQueryGenerator(provider)
    assert await generator.generate("Paris trip", run_id="run_1") == "Paris"
    sent, = calls.calls
    assert sent["extra_body"] == expected
    assert sent.get("max_completion_tokens", sent.get("max_tokens")) == 512
    assert provider.config.reasoning_effort == "high"
