"""Responses media protocol tests. No network, credentials or external storage."""

import asyncio
import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import AsyncOpenAI

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.items import AudioBlock, FileBlock, TextBlock
from sagents.v2.model.contracts import ModelMessage, ModelRequest, ModelToolDefinition
from sagents.v2.model.protocols import create_registered_model_provider
from sagents.v2.package.manifest.models import ModelCapabilityDeclaration, ModelRoute
from tests.sagents.v2.test_builtin_model_protocols_matrix import (
    FakeAsyncStream,
    FakeResponses,
)

AUDIO = AudioBlock(uri="data:audio/wav;base64,UklGRg==", mime_type="audio/wav")
VIDEO = FileBlock(
    uri="data:video/mp4;base64,AAAAIGZ0eXA=", name="secret.mp4", mime_type="video/mp4"
)
TEXT = TextBlock(text="Describe this.")
VIDEO_TOOL = {"type": "video_read", "execution": "server"}


def provider(client, audio=True, video=True):
    return create_registered_model_provider(
        ModelRoute(
            provider="openai-responses",
            model="fixture",
            capabilities=ModelCapabilityDeclaration(
                audio_input=audio,
                video_input=video,
            ),
        ),
        client=client,
    )


def request(*blocks, history=(), **kwargs):
    return ModelRequest(
        request_id="req",
        run_id="run",
        model_binding="primary",
        messages=(*history, ModelMessage(role="user", content=(TEXT, *blocks))),
        **kwargs,
    )


def terminal(*items):
    return {
        "type": "response.completed",
        "response": {
            "id": "resp_1",
            "status": "completed",
            "output": [
                *items,
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done."}],
                },
            ],
        },
    }


@pytest.mark.parametrize(
    ("audio", "video"), [(None, None), (True, False), (False, True), (True, True)]
)
async def test_independent_media_gates_and_side_effect_free_preview(audio, video):
    model = provider(object(), audio, video)
    caps = await model.capabilities("primary")
    assert caps.supports_audio_input is bool(audio)
    assert caps.supports_video_input is bool(video)
    assert caps.hosts_inline_video is bool(video)
    wire = model.diagnostic_request(request(AUDIO, VIDEO))
    a, v = wire["input"][0]["content"][1:]
    assert (a == {"type": "input_audio", "audio_url": AUDIO.uri}) is bool(audio)
    assert (v["type"] == "input_video_reference") is bool(video)
    assert wire.get("tools", []) == ([VIDEO_TOOL] if video else [])
    assert VIDEO.uri not in json.dumps(wire)


async def test_official_sdk_upload_sse_function_and_delete():
    calls = []

    async def handle(req):
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/files":
            assert b"user_data" in req.content and b"3600" in req.content
            assert b"ftyp" in req.content and b"secret.mp4" not in req.content
            return httpx.Response(200, json={"id": "file-test", "object": "file"})
        if req.method == "DELETE":
            return httpx.Response(200, json={"id": "file-test", "deleted": True})
        body = json.loads(req.content)
        assert body["stream"] and not body["store"]
        assert [t["type"] for t in body["tools"]] == ["function", "video_read"]
        assert body["tools"][1] == VIDEO_TOOL
        audio, v1, v2 = body["input"][0]["content"][1:]
        assert audio == {"type": "input_audio", "audio_url": AUDIO.uri}
        assert (
            v1
            == v2
            == {
                "type": "input_video_reference",
                "execution": "server",
                "file_id": "file-test",
            }
        )
        items = [
            {
                "id": f"v{i}",
                "type": kind,
                "call_id": f"call{i}",
                "execution": "server",
                "status": "completed",
            }
            for i, kind in enumerate(
                (
                    "video_metadata_call",
                    "video_metadata_call_output",
                    "video_read_call",
                    "video_read_call_output",
                )
            )
        ]
        events = [
            {"type": f"response.output_item.{phase}", "item": item, "output_index": i}
            for i, item in enumerate(items)
            for phase in ("added", "done")
        ]
        events.append(
            terminal(
                *items,
                {
                    "type": "function_call",
                    "id": "fc1",
                    "call_id": "c1",
                    "name": "echo",
                    "arguments": "{}",
                },
            )
        )
        data = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(
            200, text=data, headers={"content-type": "text/event-stream"}
        )

    async with AsyncOpenAI(
        api_key="test",
        base_url="https://example.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    ) as client:
        tool = ModelToolDefinition(
            name="echo", description="Echo", input_schema={"type": "object"}
        )
        events = [
            e
            async for e in provider(client).stream(
                request(AUDIO, VIDEO, VIDEO, tools=(tool,))
            )
        ]
    assert calls == [
        ("POST", "/v1/files"),
        ("POST", "/v1/responses"),
        ("DELETE", "/v1/files/file-test"),
    ]
    response = events[-1].response
    assert response.text == "Done."
    assert [c.name for c in response.tool_calls] == ["echo"]
    assert "file-test" not in response.model_dump_json()


async def test_history_tool_results_and_remote_inputs_do_not_publish():
    history = (
        ModelMessage(role="user", content=(VIDEO, AUDIO)),
        ModelMessage(role="assistant", content=(TEXT,)),
        ModelMessage(role="tool", content=(AUDIO, VIDEO), tool_call_id="call"),
    )
    remote = "https://example.invalid/private?key=secret"
    payload = provider(object()).diagnostic_request(
        request(
            VIDEO.model_copy(update={"uri": remote}),
            AUDIO.model_copy(update={"uri": remote}),
            history=history,
        )
    )
    for value in (
        VIDEO.uri,
        AUDIO.uri,
        remote,
        "input_video_reference",
        "input_audio",
        "video_read",
    ):
        assert value not in json.dumps(payload)
    assert "tools" not in provider(object()).diagnostic_request(
        request(VIDEO, tool_choice="none")
    )


def fake_client(events):
    return SimpleNamespace(
        files=SimpleNamespace(
            create=AsyncMock(return_value=SimpleNamespace(id="file-first")),
            delete=AsyncMock(return_value={"deleted": True}),
        ),
        responses=FakeResponses(FakeAsyncStream(events)),
    )


@pytest.mark.parametrize(
    "failure", ["upload", "unsupported", "client", "cancel", "incomplete", "invalid"]
)
async def test_cleanup_on_failure_and_cancellation(failure):
    client = fake_client([])
    blocks = [VIDEO]
    if failure == "upload":
        blocks.append(VIDEO.model_copy(update={"uri": "data:video/mp4;base64,AQID"}))
        client.files.create.side_effect = [
            SimpleNamespace(id="file-first"),
            RuntimeError("upload failed"),
        ]
    if failure == "invalid":
        blocks.append(VIDEO.model_copy(update={"uri": "data:video/mp4;base64,!"}))
    if failure == "client":
        client.responses.stream.values = [
            terminal({"type": "video_read_call", "execution": "client"})
        ]
    if failure == "unsupported":
        client.responses.stream.values = [terminal({"type": "unexpected_item"})]
    if failure == "cancel":
        client.responses.create = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else SageV2Error):
        async for _ in provider(client).stream(request(*blocks)):
            pass
    client.files.delete.assert_awaited_once_with("file-first")


async def test_replay_uploads_a_fresh_file_and_deletion_failure_keeps_answer(caplog):
    client = fake_client([terminal()])
    client.files.create.side_effect = [
        SimpleNamespace(id="file-a"),
        SimpleNamespace(id="file-b"),
    ]
    client.files.delete.side_effect = RuntimeError("do not log secrets")
    model = provider(client)
    original = request(VIDEO)
    for _ in range(2):
        events = [e async for e in model.stream(original)]
        assert events[-1].response.text == "Done."
    assert [
        c["input"][0]["content"][-1]["file_id"] for c in client.responses.calls
    ] == ["file-a", "file-b"]
    assert client.files.delete.await_count == 2
    assert "relying on Files API expiry" in caplog.text
    assert "do not log secrets" not in caplog.text


@pytest.mark.parametrize("local", [False, True])
async def test_builder_attaches_workspace_files_to_the_next_responses_request(
    tmp_path, local
):
    from importlib.resources import files

    from sagents.v2.contracts.commands import InputItem, StartRun
    from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
    from sagents.v2.contracts.run_state import RunState
    from tests.sagents.v2.test_image_attachment_composition import _media_application

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for filename in ("audio.wav", "video.mp4"):
        sample = files("sagents.v2.model").joinpath("probe_media", filename)
        (workspace / filename).write_bytes(sample.read_bytes())

    calls = [
        {
            "type": "function_call",
            "name": f"analyze_{kind}",
            "call_id": f"c_{kind}",
            "id": f"fc_{kind}",
            "arguments": json.dumps({f"{kind}_path": filename}),
        }
        for kind, filename in [("audio", "audio.wav"), ("video", "video.mp4")]
    ]
    first = terminal()
    first["response"]["output"] = calls
    client = fake_client([])
    client.responses = SimpleNamespace(
        create=AsyncMock(
            side_effect=[
                FakeAsyncStream([first]),
                FakeAsyncStream(
                    [terminal({"type": "video_read_call", "execution": "server"})]
                ),
            ]
        )
    )
    if local:
        # A valid MP4 free box makes a sparse file above both historical caps.
        with (workspace / "video.mp4").open("r+b") as file:
            file.seek(0, 2)
            size = 40 * 1024 * 1024
            file.write(size.to_bytes(4, "big") + b"free")
            file.seek(size - 9, 1)
            file.write(b"\0")
        read = {
            **READ,
            "modalities": ["frames"],
            "frames": {"fps": 1},
            "start_seconds": 0,
            "end_seconds": 4,
        }
        client.responses.create.side_effect = [
            FakeAsyncStream([first]),
            FakeAsyncStream([terminal(META)]),
            FakeAsyncStream([terminal(read)]),
            FakeAsyncStream([terminal()]),
        ]
    app = await _media_application(
        tmp_path, local_provider(client) if local else provider(client)
    )
    try:
        agent = app.loaded_agents[-1]
        stream = await app.entrypoint().run_stream(
            StartRun(
                agent_id=agent.id,
                resolved_spec_hash=agent.composition_hash,
                input=(InputItem(role="user", content=(TEXT,)),),
                idempotency_key="responses-media",
            ),
            RequestContext(
                actor=ActorRef(
                    principal_id="owner",
                    principal_type=PrincipalType.USER,
                    tenant_id="tenant",
                )
            ),
            agent=agent,
        )
        async with asyncio.timeout(15):
            result = await stream.wait()
        assert result.state == RunState.COMPLETED
        initial, followup, *more = [
            call.kwargs for call in client.responses.create.await_args_list
        ]
        if local:
            assert len(more) == 2
            assert more[0]["input"][-1]["output"]["duration_seconds"] == 4
            assert len(more[1]["input"][-1]["output"]["frames"]) == 4
            assert "450 frames" in followup["instructions"]
            assert "1200 seconds" in followup["instructions"]
            for payload in [followup, *more]:
                wire = json.dumps(payload)
                assert "sage-workspace-video:" not in wire and "data:video/" not in wire
                assert len(wire) < 1024 * 1024
            client.files.create.assert_not_awaited()
            return
        assert {"analyze_audio", "analyze_video"} <= {
            t["name"] for t in initial["tools"]
        }
        assert VIDEO_TOOL in followup["tools"]
        parts = [
            p
            for m in followup["input"]
            if m.get("role") == "user"
            for p in m["content"]
        ]
        assert any(
            p["type"] == "input_audio"
            and p["audio_url"].startswith("data:audio/wav;base64,UklGR")
            for p in parts
        )
        assert {
            "type": "input_video_reference",
            "execution": "server",
            "file_id": "file-first",
        } in parts
        assert (
            client.files.create.await_args.kwargs["file"][1]
            == (workspace / "video.mp4").read_bytes()
        )
        client.files.delete.assert_awaited_once_with("file-first")
    finally:
        await app.close()


def test_workspace_m4a_uses_the_responses_audio_mp4_mime():
    block = AudioBlock(uri="data:audio/m4a;base64,AAAA", mime_type="audio/m4a")
    wire = provider(object()).diagnostic_request(request(block))
    assert wire["input"][-1]["content"][-1]["audio_url"] == "data:audio/mp4;base64,AAAA"


def local_provider(client, rounds=8, **extra):
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("requires ffmpeg and ffprobe")
    return create_registered_model_provider(
        ModelRoute(
            provider="openai-responses",
            model="any-video-model",
            capabilities=ModelCapabilityDeclaration(multimodal=True, video_input=True),
            request={
                "extra": {
                    "video_execution": "client",
                    "max_video_rounds": rounds,
                    **extra,
                    "store": True,
                }
            },
        ),
        client=client,
    )


META = {
    "type": "video_metadata_call",
    "call_id": "meta",
    "video_id": "clip_1",
    "execution": "client",
}
READ = {
    "type": "video_read_call",
    "call_id": "read",
    "video_id": "clip_1",
    "status": "completed",
    "modalities": ["frames", "audio"],
    "start_seconds": 0.25,
    "end_seconds": 1.25,
    "frames": {
        "fps": 2,
        "crop": {"x": 0, "y": 0, "width": 120, "height": 80},
        "size": {"width": 60, "height": 40},
    },
}


@pytest.mark.parametrize("workspace", [False, True])
async def test_client_reads_locally_and_replays_complete_outputs(tmp_path, workspace):
    import base64
    import io
    import subprocess
    import wave
    from contextlib import AsyncExitStack

    from PIL import Image

    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "fixture.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=160x96:r=8:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=2",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    encrypted = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "encrypted_content": "opaque",
    }
    function = {
        "type": "function_call",
        "id": "fc1",
        "call_id": "f1",
        "name": "echo",
        "arguments": "{}",
    }
    rounds = []

    async def handle(req):
        assert req.url.path == "/v1/responses"
        body = json.loads(req.content)
        assert body["store"] is False and body["parallel_tool_calls"] is False
        assert body["include"] == ["reasoning.encrypted_content"]
        assert body["tools"][-1] == {"type": "video_read", "execution": "client"}
        assert (
            not {"previous_response_id", "video_execution", "max_video_rounds"}
            & body.keys()
        )
        assert video.uri not in req.content.decode()
        items = body["input"]
        assert (
            items[0]["content"][1:]
            == [
                {
                    "type": "input_video_reference",
                    "execution": "client",
                    "video_id": "clip_1",
                }
            ]
            * 2
        )
        rounds.append(items)
        if len(rounds) == 1:
            event = terminal(encrypted, META)
        elif len(rounds) == 2:
            assert items[1]["encrypted_content"] == "opaque"
            assert items[2] == META and items[3]["type"] == "message"
            assert items[-1] == {
                "type": "video_metadata_call_output",
                "call_id": "meta",
                "execution": "client",
                "output": {
                    "width": 160,
                    "height": 96,
                    "duration_seconds": 2,
                    "source_fps": 8,
                    "has_audio": True,
                },
            }
            event = terminal(READ)
        else:
            assert items[: len(rounds[1])] == rounds[1]
            assert items[-3] == {**READ, "execution": "client"}
            assert (
                items[-1]["type"] == "video_read_call_output"
                and items[-1]["status"] == "completed"
            )
            result = items[-1]["output"]
            assert [f["timestamp_seconds"] for f in result["frames"]] == [0.25, 0.75]

            def decode(url):
                return io.BytesIO(base64.b64decode(url.split(",")[1]))

            with Image.open(decode(result["frames"][0]["image_url"])) as im:
                assert im.format == "JPEG" and im.size == (60, 40)
            assert result["audio"]["start_seconds"] == 0.25
            with wave.open(decode(result["audio"]["audio_url"])) as wav:
                assert (wav.getframerate(), wav.getnframes()) == (24000, 24000)
            event = terminal(function)
        event["response"]["usage"] = {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
        }
        return httpx.Response(
            200,
            text=f"data: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncExitStack() as stack:
        if workspace:
            from sagents.v2.runtime.artifact.plugins.ephemeral import (
                InMemoryArtifactStore,
            )
            from sagents.v2.runtime.artifact.workspace_images import (
                bind_image_workspace,
            )
            from sagents.v2.runtime.artifact.workspace_video import bind_workspace_video
            from tests.sagents.v2.test_local_workspace_sandbox_matrix import provision

            issuer, sandbox = await provision(
                tmp_path,
                process_enabled=False,
                max_total_bytes=1_000_000,
                max_file_bytes=500_000,
            )
            stack.push_async_callback(sandbox.destroy)
            runtime = SimpleNamespace(
                sandbox=sandbox,
                grant_issuer=issuer,
                artifact_store=InMemoryArtifactStore(),
                virtual_path=sandbox.filesystem.normalize_path,
            )
            invocation = SimpleNamespace(
                call=SimpleNamespace(owner_run_id="run_1", tool_call_id="call_1")
            )
            uri, size = await bind_workspace_video(
                runtime, invocation, path.name, "video/mp4"
            )
            stack.enter_context(bind_image_workspace(runtime))
        else:
            uri = (
                "data:video/mp4;base64," + base64.b64encode(path.read_bytes()).decode()
            )
            size = path.stat().st_size
        video = VIDEO.model_copy(update={"uri": uri, "size": size})
        async with AsyncOpenAI(
            api_key="test",
            base_url="https://example.invalid/v1",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        ) as client:
            tool = ModelToolDefinition(
                name="echo", description="Echo", input_schema={"type": "object"}
            )
            events = [
                e
                async for e in local_provider(client).stream(
                    request(video, video, tools=(tool,)).model_copy(
                        update={"run_id": "run_1"}
                    )
                )
            ]
    assert len(rounds) == 3
    response = events[-1].response
    assert response.text == "Done." and [c.name for c in response.tool_calls] == [
        "echo"
    ]
    assert (response.usage.input_tokens, response.usage.output_tokens) == (30, 15)
    assert "opaque" not in response.model_dump_json()
    assert response.provider_metadata["video_reads"] == [
        {"clip": 1, "duration_seconds": 2},
        {
            "clip": 1,
            "requested_start_seconds": 0.25,
            "requested_end_seconds": 1.25,
            "frame_count": 2,
            "first_frame_seconds": 0.25,
            "last_frame_seconds": 0.75,
            "fps": 2,
            "width": 60,
            "height": 40,
            "audio_start_seconds": 0.25,
            "audio_end_seconds": 1.25,
        },
    ]
    assert "base64" not in response.model_dump_json()


def test_judge_sees_only_numeric_video_sampling_evidence():
    from sagents.v2.agent.policy import LLMContinuationJudge
    from tests.sagents.v2.test_continuation_judge_matrix import _context, _response

    rows = [
        {
            "frame_count": 180,
            "audio_start_seconds": 1740,
            "clip": "private.mp4",
            "audio_url": "private-data",
            "unrelated": 99,
        }
    ]
    response = _response().model_copy(
        update={"provider_metadata": {"video_reads": rows}}
    )
    trace, _ = LLMContinuationJudge(object())._judge_input(_context(response=response))
    assert '"frame_count": 180' in trace and '"audio_start_seconds": 1740' in trace
    assert "private" not in trace and "unrelated" not in trace


@pytest.mark.parametrize(
    "items",
    [
        [{**META, "video_id": "../../other.mp4"}],
        [META, META],
        [{**META, "execution": "server"}],
        [{**READ, "status": "in_progress"}],
        [{**META, "type": "video_metadata_call_output"}],
        [
            META,
            {
                "type": "function_call",
                "call_id": "f",
                "name": "echo",
                "arguments": "{}",
            },
        ],
    ],
)
async def test_client_rejects_untrusted_calls_before_continuation(items):
    client = fake_client([terminal(*items)])
    with pytest.raises(SageV2Error):
        _ = [e async for e in local_provider(client).stream(request(VIDEO))]
    assert len(client.responses.calls) == 1
    assert client.responses.stream.closed
    client.files.create.assert_not_awaited()


async def test_client_stops_at_round_limit():
    client = fake_client([terminal(META)])
    with pytest.raises(SageV2Error):
        _ = [e async for e in local_provider(client, rounds=1).stream(request(VIDEO))]
    assert len(client.responses.calls) == 1 and client.responses.stream.closed


async def test_client_returns_safe_error_for_undecodable_input():
    from sagents.v2.model.plugins._shared.responses_video import LocalVideo

    result = await LocalVideo(b"not media").read(READ)
    assert isinstance(result, str) and "/" not in result and "not media" not in result


async def test_client_interrupted_stream_never_performs_an_unconfirmed_read():
    client = fake_client(
        [
            {"type": "response.output_item.done", "item": META},
            {"type": "response.output_text.delta", "delta": "intermediate"},
        ]
    )
    with pytest.raises(SageV2Error) as err:
        _ = [e async for e in local_provider(client).stream(request(VIDEO))]
    assert err.value.info.code == "model.stream_incomplete"
    assert len(client.responses.calls) == 1 and client.responses.stream.closed


async def test_client_cancellation_closes_pending_read():
    class BlockedStream(FakeAsyncStream):
        async def _iterate(self):
            yield {"type": "response.output_item.done", "item": META}
            raise asyncio.CancelledError

    stream = BlockedStream([])
    client = SimpleNamespace(responses=FakeResponses(stream))
    with pytest.raises(asyncio.CancelledError):
        _ = [e async for e in local_provider(client).stream(request(VIDEO))]
    assert len(client.responses.calls) == 1 and stream.closed


@pytest.mark.parametrize(
    "protocol",
    [
        "openai-responses",
        "openai-chat-completions",
        "gemini-generate-content",
        "anthropic-messages",
    ],
)
def test_route_body_budget_is_local_to_each_protocol(protocol):
    extra = {"max_request_bytes": 654321}
    if protocol == "openai-responses":
        extra.update(
            video_execution="client", max_video_frames=88, max_video_frame_bytes=123456
        )
    route = ModelRoute(provider=protocol, model="test", request={"extra": extra})
    provider = create_registered_model_provider(route, client=object())
    assert provider.config.max_request_bytes == 654321
    assert not set(extra).intersection(provider.config.extra_body)
    if protocol == "openai-responses":
        assert provider.config.max_video_frames == 88
        assert provider.config.max_video_frame_bytes == 123456


def test_route_instructions_and_video_budgets_are_both_visible():
    model = local_provider(
        object(), instructions="Use timestamps.", max_video_frames=42
    )
    wire = model.diagnostic_request(request(VIDEO))
    assert wire["instructions"].startswith("Use timestamps.")
    assert "42 frames" in wire["instructions"]
    assert "instructions" not in wire.get("extra_body", {})


async def test_workspace_video_open_enforces_binding_identity_and_file_policy(tmp_path):
    from sagents.v2.model.plugins._shared.responses_video import LocalVideo
    from sagents.v2.runtime.artifact.plugins.ephemeral import InMemoryArtifactStore
    from sagents.v2.runtime.artifact.workspace_images import bind_image_workspace
    from sagents.v2.runtime.artifact.workspace_video import (
        bind_workspace_video,
        resolve_workspace_video,
    )
    from tests.sagents.v2.test_local_workspace_sandbox_matrix import provision

    issuer, sandbox = await provision(tmp_path, process_enabled=False)
    runtime = SimpleNamespace(
        sandbox=sandbox,
        grant_issuer=issuer,
        artifact_store=InMemoryArtifactStore(),
        virtual_path=sandbox.filesystem.normalize_path,
    )
    invocation = SimpleNamespace(
        call=SimpleNamespace(owner_run_id="run_1", tool_call_id="call_1")
    )
    path = tmp_path / "source.mp4"
    try:
        path.write_bytes(b"x" * 1025)
        with pytest.raises(ValueError):
            await bind_workspace_video(runtime, invocation, path.name, "video/mp4")
        path.write_bytes(b"original")
        uri, size = await bind_workspace_video(
            runtime, invocation, path.name, "video/mp4"
        )
        assert size == 8 and path.name not in uri
        with bind_image_workspace(runtime):
            with pytest.raises(ValueError):
                await resolve_workspace_video(uri, "another_run")
            with pytest.raises(ValueError):
                await resolve_workspace_video(
                    "sage-workspace-video:../../source.mp4", "run_1"
                )
            ref = await resolve_workspace_video(uri, "run_1")
            with ref.open() as source:
                assert source.read() == b"original"
            assert source.closed
            other = tmp_path / "other.mp4"
            other.write_bytes(b"replaced")
            other.replace(path)
            with pytest.raises(ValueError, match="changed"), ref.open():
                pytest.fail("replacement file opened")
            assert "Attach it again" in await LocalVideo(ref).read(META)
            path.rename(other)
            path.symlink_to(other)
            with (
                pytest.raises((PermissionError, ValueError, OSError, SageV2Error)),
                ref.open(),
            ):
                pytest.fail("symlink opened")
        with pytest.raises(ValueError), ref.open():
            pytest.fail("unbound file opened")
    finally:
        await sandbox.destroy()


@pytest.mark.parametrize(
    "duration",
    [pytest.param(0.0125, id="minimum-300-samples-at-nonzero-start"), 30, 120, 180],
)
async def test_video_read_audio_respects_interval_across_overlapping_timestamps(
    tmp_path, duration
):
    import base64
    import subprocess

    from sagents.v2.model.plugins._shared.responses_video import LocalVideo

    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("requires ffmpeg and ffprobe")

    # Simulate edits with 16 ms of overlap every two seconds. A tone near the
    # end of the timeline catches implementations that just cut off the tail.
    path = tmp_path / "edited.mkv"
    start = 1.25
    end = start + duration
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=s=64x48:r=1:d={end + 2}",
            "-f",
            "lavfi",
            "-i",
            f"sine=r=24000:d={end + 2}",
            "-af",
            f"asetpts=PTS-floor(T/2)*0.016/TB,volume=0:enable='lt(t,{end - 0.18})'",
            "-c:a",
            "pcm_s16le",
            "-c:v",
            "mpeg4",
            str(path),
        ],
        check=True,
    )
    result = await LocalVideo(path.read_bytes()).read(
        {**READ, "start_seconds": start, "end_seconds": end, "modalities": ["audio"]}
    )
    assert result["audio"]["start_seconds"] == start
    url = result["audio"]["audio_url"]
    clip = tmp_path / ("track.wav" if duration <= 30 else "track.m4a")
    clip.write_bytes(base64.b64decode(url.split(",", 1)[1], validate=True))
    # The provider checks decoded samples, not the container duration.
    pcm = await asyncio.to_thread(
        subprocess.check_output,
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(clip), "-f", "s16le", "pipe:1"],
    )
    samples = memoryview(pcm).cast("h")
    # AAC decoders may include a final partial frame. WAV must be exact.
    tolerance = 0 if duration <= 30 else 0.1
    assert duration <= len(samples) / 24000 <= duration + tolerance
    assert max(samples[-4800:]) > 1000


async def test_sparse_frames_audio_limit_and_bounded_history(tmp_path):
    import subprocess

    from sagents.v2.model.plugins._shared.responses_media import ResponsesMedia
    from sagents.v2.model.plugins._shared.responses_video import LocalVideo

    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "long.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=64x48:r=1:d=1202",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono:d=1202",
            "-c:a",
            "aac",
            "-c:v",
            "mpeg4",
            str(path),
        ],
        check=True,
    )
    video = LocalVideo(path.read_bytes())
    call = {
        **READ,
        "start_seconds": 0,
        "end_seconds": 1201,
        "modalities": ["frames"],
        "frames": {"fps": 0.1},
    }
    data = await video.read(call)
    assert (
        len(data["frames"]) == 121 and data["frames"][-1]["timestamp_seconds"] == 1200
    )
    assert "450" in await video.read({**call, "frames": {"fps": 1}})
    assert "budget" in await video.read(call, budget=200)
    audio = {**call, "modalities": ["audio"]}
    assert "1200" in await video.read(audio)
    for seconds in (60, 30):
        limited = LocalVideo(video.data, max_audio_seconds=seconds)
        rejected = await limited.read({**audio, "end_seconds": seconds + 1})
        assert f"{seconds} seconds" in rejected
        accepted = await limited.read({**audio, "end_seconds": seconds})
        assert accepted["audio"]["start_seconds"] == 0
    data = await video.read({**audio, "end_seconds": 1200}, budget=32_000_000)
    assert data["audio"]["audio_url"].startswith("data:audio/mp4;base64,")
    before = [
        {
            "role": "user",
            "content": [
                {"type": "input_video_reference", "video_id": "clip_1"},
                {"type": "input_audio", "audio_url": "private-data"},
            ],
        },
        META,
        {
            "type": "video_metadata_call_output",
            "call_id": "meta",
            "output": {"duration_seconds": 1202},
        },
        {**audio, "end_seconds": 1200},
        {"type": "video_read_call_output", "call_id": "read", "output": data},
        {"role": "assistant", "content": "0 to 1200: silence"},
    ]
    after = ResponsesMedia.compact_history(before, [{**audio, "call_id": "next"}])
    wire = json.dumps(after)
    assert "0 to 1200: silence" in wire and "video_metadata_call_output" in wire
    assert "video_read_call" not in wire and "audio_url" not in wire
    assert before[4]["output"]["audio"]["audio_url"]


def _stream_error(response_id):
    events = [
        {
            "type": "error",
            "error": {
                "code": "server_error",
                "type": "server_error",
                "message": "Internal error. Include request ID req_example123 in your message.",
            },
        },
        {"type": "error", "code": "invalid_provider_response"},
    ]
    if response_id:
        events.insert(0, {"type": "response.created", "response": {"id": response_id}})
    return FakeAsyncStream(events)


@pytest.mark.parametrize("failed_id", ["resp_failed", None])
async def test_error_id_is_per_http_response_not_last_success(failed_id):
    from sagents.v2.model.failures import failure_from_error

    client = fake_client([])
    client.responses.create = AsyncMock(
        side_effect=[
            FakeAsyncStream([terminal(META)]),
            _stream_error(failed_id),
        ]
    )
    with pytest.raises(SageV2Error) as exc:
        _ = [e async for e in local_provider(client).stream(request(VIDEO))]
    failure = failure_from_error(exc.value.info)
    assert failure.response_id == failed_id
    assert failure.request_id == "req_example123"
    assert (
        failure.kind.value == "server_error" and failure.native_code == "server_error"
    )
    assert failure.phase != "video_read" and exc.value.info.retryable


async def test_media_recovery_and_cross_run_replay_through_builder(tmp_path):
    from importlib.resources import files

    from sagents.v2.contracts.commands import InputItem, RunConfig, StartRun
    from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
    from sagents.v2.contracts.run_state import RunState
    from tests.sagents.v2.test_image_attachment_composition import _media_application

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "shot.mp4"
    source.write_bytes(
        files("sagents.v2.model").joinpath("probe_media", "video.mp4").read_bytes()
    )

    def attach(key):
        step = terminal()
        step["response"]["output"] = [
            {
                "type": "function_call",
                "name": "analyze_video",
                "id": "fc_" + key,
                "call_id": "call_" + key,
                "arguments": json.dumps({"video_path": "shot.mp4"}),
            }
        ]
        return FakeAsyncStream([step])

    def sample():
        return FakeAsyncStream(
            [terminal({**READ, "modalities": ["frames"], "frames": {"fps": 2}})]
        )

    first_note = terminal()
    first_note["response"]["output"][0]["content"][0]["text"] = "0.25 s: a blue sign"
    client = fake_client([])
    calls = [
        attach("original"),
        sample(),
        _stream_error("resp_failed"),
        attach("fresh"),
        sample(),
        _stream_error("resp_again"),
        sample(),
        _stream_error("resp_second"),
        sample(),
        FakeAsyncStream([first_note]),
        FakeAsyncStream([terminal()]),
    ]
    client.responses.create = AsyncMock(side_effect=calls)
    app = await _media_application(tmp_path, local_provider(client))
    try:
        agent = app.loaded_agents[-1]
        context = RequestContext(
            actor=ActorRef(
                principal_id="owner",
                principal_type=PrincipalType.USER,
                tenant_id="tenant",
            )
        )

        async def run(key, session_id=None, retries=2):
            stream = await app.entrypoint().run_stream(
                StartRun(
                    session_id=session_id,
                    agent_id=agent.id,
                    resolved_spec_hash=agent.composition_hash,
                    config=RunConfig(transient_retry_limit=retries),
                    input=(InputItem(role="user", content=(TextBlock(text=key),)),),
                    idempotency_key=key,
                ),
                context,
                agent=agent,
            )
            async with asyncio.timeout(25):
                return await stream.wait()

        failed = await run("attach-in-old-run", retries=0)
        assert failed.state == RunState.FAILED
        assert client.responses.create.await_count == 3
        recovered = await run("inspect-afresh", failed.session_id)
        assert recovered.state == RunState.COMPLETED
        source.unlink()
        later = await run("recall-previous-observation", failed.session_id)
        assert later.state == RunState.COMPLETED
        sent = [c.kwargs for c in client.responses.create.await_args_list]
        assert len(sent) == 11
        assert "input_video_reference" not in json.dumps(sent[3])
        for idx, secs, count in [(4, 1200, 450), (6, 60, 225), (8, 30, 112)]:
            assert f"{secs} seconds" in sent[idx]["instructions"]
            assert f"{count} frames" in sent[idx]["instructions"]
            assert "video_read_retry" not in sent[idx]
            assert len(sent[idx + 1]["input"][-1]["output"]["frames"]) == 2
        replay = json.dumps(sent[-1], ensure_ascii=False)
        assert "0.25 s: a blue sign" in replay and "first_frame_seconds" in replay
        assert "not replayed" in replay and "input_video_reference" not in replay
        assert "sage-workspace-video:" not in replay and "base64," not in replay
    finally:
        await app.close()


async def test_receipts_survive_tool_calls_without_replaying_media_or_reasoning():
    from sagents.v2.agent.policy import LLMContinuationJudge
    from sagents.v2.model.contracts import ModelToolCall
    from sagents.v2.model.media_evidence import media_evidence
    from sagents.v2.model.plugins._shared.responses_media import ResponsesMedia
    from tests.sagents.v2.test_continuation_judge_matrix import _context

    model = local_provider(object())
    media = ResponsesMedia(
        model.config.capabilities, tools_disabled=False, execution="client"
    )
    media.sent_segment = True
    media.remember_observations(
        [
            {"type": "reasoning", "encrypted_content": "opaque"},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "5s bell"}],
            },
        ]
    )
    data = media_evidence(
        {
            "media_observations": media.observations,
            "video_reads": [{"clip": 1, "frame_count": 7, "other": "private.mp4"}],
            "audio_inputs": 1,
        }
    )
    msg = ModelMessage(
        role="assistant",
        content=(TextBlock(text="9s fade"),),
        metadata=data,
        tool_calls=(ModelToolCall(tool_call_id="t1", name="echo", arguments={}),),
    )
    trace, _ = LLMContinuationJudge(object())._judge_input(_context(ledger=(msg,)))
    wire = json.dumps(model.diagnostic_request(request(history=(msg,))))
    for text in [trace, wire]:
        assert "5s bell" in text and "9s fade" in text and "frame_count" in text
        assert "private.mp4" not in text and "opaque" not in text
    assert "media_observations" not in media_evidence(
        {**data, "media_observations": "data:audio/mp4;base64,abc"}
    )


async def test_retry_enforces_separation_and_does_not_invent_observations():
    from sagents.v2.model.plugins._shared.responses_media import ResponsesMedia

    media = ResponsesMedia(
        local_provider(object()).config.capabilities,
        tools_disabled=False,
        execution="client",
        retry=1,
    )
    video = SimpleNamespace(read=AsyncMock())
    media.pending["test"] = {"video_id": "clip_1"}
    media.local["clip_1"] = video
    result = await media.fulfill([dict(READ)], 100000)
    assert "frames-only" in result[0]["output"]
    assert not media.sent_segment and not media.video_reads
    video.read.assert_not_awaited()


@pytest.mark.parametrize("audio_input", [True, False])
async def test_alternate_audio_delivery_is_explicit_bounded_and_not_replayed(
    audio_input,
):
    from sagents.v2.model.plugins._shared.responses_media import ResponsesMedia

    caps = local_provider(object()).config.capabilities.model_copy(
        update={"supports_audio_input": audio_input}
    )
    media = ResponsesMedia(caps, tools_disabled=False, execution="client", retry=1)
    media.pending["test"] = {"video_id": "clip_1"}
    media.local["clip_1"] = SimpleNamespace(
        read=AsyncMock(
            return_value={"audio": {"audio_url": AUDIO.uri, "start_seconds": 0.25}}
        ),
        metadata={"duration_seconds": 1.0},
    )
    call = {**READ, "modalities": ["audio"]}
    results = await media.fulfill([call], 20000)
    assert len(results) == (2 if audio_input else 1)
    assert results[0]["call_id"] == call["call_id"]
    assert media.video_reads[0]["audio_end_seconds"] == 1.0
    if audio_input:
        assert results[1]["content"][-1] == {
            "type": "input_audio",
            "audio_url": AUDIO.uri,
        }
    else:
        assert results[0]["output"]["audio"]["audio_url"] == AUDIO.uri
    replay = media.compact_history([call, *results], [META])
    assert "failed" not in json.dumps(replay)
    assert AUDIO.uri not in json.dumps(replay)
    rejected = await media.fulfill([{**call, "call_id": "no_room"}], 80)
    assert len(rejected) == 1 and "too large" in rejected[0]["output"]
    assert len(media.video_reads) == 1 and not media.sent_segment


async def test_sdk_nested_sse_error_retains_current_response_and_support_id():
    from sagents.v2.model.failures import failure_from_error

    async def handle(req):
        events = _stream_error("resp_current").values
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(
            200, text=body, headers={"content-type": "text/event-stream"}
        )

    async with AsyncOpenAI(
        api_key="test",
        base_url="https://example.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    ) as client:
        with pytest.raises(SageV2Error) as exc:
            _ = [e async for e in provider(client).stream(request(TEXT))]
    failure = failure_from_error(exc.value.info)
    assert (
        failure.kind.value == "server_error" and failure.response_id == "resp_current"
    )
    assert failure.request_id == "req_example123"


def test_historical_reference_without_assistant_boundary_is_never_opened():
    stale = VIDEO.model_copy(
        update={"uri": "sage-workspace-video:video-ref-" + "a" * 64}
    )
    model = local_provider(object())
    for metadata in ({"source_run_id": "old_run"}, {"tool_context": True}):
        older = ModelMessage(role="user", content=(stale,), metadata=metadata)
        wire = model.diagnostic_request(request(TEXT, history=(older,)))
        assert "input_video_reference" not in json.dumps(wire)
        assert "tools" not in wire and "Reattach" in json.dumps(wire)


@pytest.mark.parametrize(
    ("video_reply", "expected"),
    [
        ("blue, yellow", "supported"),
        ("yellow, blue", "unsupported"),
        ("input_video_reference is not supported", "unsupported"),
        ("video_read is not supported", "unsupported"),
        ("upload denied", "error"),
        ("audio rejected", "supported"),
    ],
)
async def test_responses_settings_probe_uses_real_media_and_cleans_upload(
    video_reply, expected
):
    import base64
    from importlib.resources import files

    from sagents.v2.model.capability_contracts import ModelCapabilityProbeRequest

    samples = files("sagents.v2.model").joinpath("probe_media")
    calls = []

    async def handle(req):
        if req.url.path == "/v1/files":
            assert req.method == "POST"
            assert samples.joinpath("video.mp4").read_bytes() in req.content
            assert b"3600" in req.content and b"user_data" in req.content
            calls.append("upload")
            if video_reply == "upload denied":
                return httpx.Response(403, json={"error": {"message": video_reply}})
            return httpx.Response(200, json={"id": "file-probe", "object": "file"})
        if req.method == "DELETE":
            assert req.url.path == "/v1/files/file-probe"
            calls.append("delete")
            return httpx.Response(200, json={"id": "file-probe", "deleted": True})

        assert req.url.path == "/v1/responses"
        body = json.loads(req.content)
        answer = "OK"
        for item in body["input"]:
            for part in item.get("content", []):
                if part["type"] == "input_audio":
                    uri = part["audio_url"]
                    assert uri.startswith("data:audio/wav;base64,")
                    assert (
                        base64.b64decode(uri.split(",")[1])
                        == samples.joinpath("audio.wav").read_bytes()
                    )
                    calls.append("audio")
                    if video_reply == "audio rejected":
                        return httpx.Response(
                            422,
                            json={
                                "error": {
                                    "message": "input_audio is not supported private-detail"
                                }
                            },
                        )
                    answer = "maple lantern"
                elif part["type"] == "input_video_reference":
                    assert (
                        part["file_id"] == "file-probe"
                        and part["execution"] == "server"
                    )
                    assert VIDEO_TOOL in body["tools"]
                    calls.append("video")
                    if "not supported" in video_reply:
                        return httpx.Response(
                            400, json={"error": {"message": video_reply}}
                        )
                    answer = (
                        "blue yellow"
                        if video_reply == "audio rejected"
                        else video_reply
                    )
        event = terminal()
        event["response"]["output"][0]["content"][0]["text"] = answer
        return httpx.Response(
            200,
            text=f"data: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="test",
        base_url="https://example.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    ) as client:
        profile = await provider(client, audio=None, video=None).probe_capabilities(
            ModelCapabilityProbeRequest(
                model_binding="primary",
                route_fingerprint="sha256:route",
                max_output_tokens=128,
                reasoning_efforts=(),
            )
        )

    assert profile.supports("audio_input") is (video_reply != "audio rejected")
    assert "private-detail" not in profile.model_dump_json()
    assert profile.outcome("video_input").status.value == expected, profile.outcome(
        "video_input"
    ).model_dump_json()
    assert calls.count("audio") == 1
    assert [item for item in calls if item != "audio"] == (
        ["upload"] if video_reply == "upload denied" else ["upload", "video", "delete"]
    )
    saved = create_registered_model_provider(
        ModelRoute(
            provider="openai-responses", model="fixture", capability_profile=profile
        ),
        client=object(),
    )
    caps = await saved.capabilities("primary")
    assert caps.supports_audio_input is (video_reply != "audio rejected")
    assert caps.supports_video_input is (expected == "supported")
    if expected == "error":
        assert profile.media_support("video_input") is None
