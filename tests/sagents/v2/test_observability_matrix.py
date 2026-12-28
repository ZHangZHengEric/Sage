"""Diagnostics are optional projections and never participate in recovery."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from typing import Mapping, Sequence

from sagents.v2.model.provider import ModelProvider

import json
from io import StringIO

import pytest

from sagents.v2.contracts.items import TextBlock, UsageSummary
from sagents.v2.contracts.run_state import RunState
from sagents.v2.model import ModelRequest, RecordingModelProvider
from sagents.v2.model.contracts import (
    ModelEventKind,
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
)
from sagents.v2.runtime.observability import LogLevel, StructuredLogger, structured_log_context
from sagents.v2.runtime.observability.plugins.filesystem import FilesystemDiagnosticSink
from sagents.v2.runtime.observability.plugins.logging_filesystem import FilesystemLogSink
from sagents.v2.runtime.observability.plugins.diagnostic_noop import NoopDiagnosticSink
from sagents.v2.runtime.observability.plugins.trace_noop import NoopTraceSink
from sagents.v2.runtime.observability.plugins.otlp import OtlpTraceSink
from sagents.v2.runtime.observability.plugins.logging_stdout import StdoutLogSink
from sagents.v2.runtime.extensions.official import builtin_extension_registry
from sagents.v2.testing.plugins.scripted_model import (
    ScriptedModelProvider,
    ScriptedModelStep,
)


@pytest.mark.parametrize(
    ("state", "status", "event", "level"),
    (
        (RunState.COMPLETED, "ok", "agent.run.completed", "info"),
        (RunState.FAILED, "error", "agent.run.failed", "error"),
        (RunState.CANCELLED, "unset", "agent.run.cancelled", "warning"),
        (RunState.SUSPENDED, "unset", "agent.run.suspended", "info"),
    ),
)
def test_run_outcomes_have_distinct_observability(state, status, event, level):
    from sagents.v2.agent.observed import _run_outcome_observation

    observed_status, observed_event, _message, observed_level = (
        _run_outcome_observation(state)
    )

    assert observed_status.value == status
    assert observed_event == event
    assert observed_level == level


def test_stage_timing_keeps_failure_and_correlation_without_exception_payload():
    from sagents.v2.runtime.observability.timing import log_duration

    logs = _CapturingLogSink()
    logger = StructuredLogger(logs, "test")
    with pytest.raises(ValueError, match="private"):
        with structured_log_context(correlation_id="timing-request", run_id="run"):
            with log_duration(logger, "test.stage", "阶段结束"):
                raise ValueError("private")
    record = logs.records[0]
    assert record.correlation_id == "timing-request"
    assert record.run_id == "run"
    assert record.level == LogLevel.DEBUG
    assert record.attributes["outcome"] == "failed"
    assert record.attributes["duration_ms"] >= 0
    assert "private" not in record.model_dump_json()


@pytest.mark.asyncio
async def test_recording_sink_keeps_requests_and_redacts_secrets(tmp_path):
    sink = FilesystemDiagnosticSink(tmp_path / "diagnostics")
    response = ModelResponse(
        response_id="response_1",
        text="done",
        finish_reason="stop",
        usage=UsageSummary(
            reported=True,
            input_tokens=10,
            output_tokens=5,
            models=("model_1",),
            provider_usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_write_tokens": 1,
            },
        ),
    )
    provider = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(
                        kind=ModelEventKind.TEXT_DELTA,
                        delta="done",
                    ),
                    ModelStreamEvent(
                        kind=ModelEventKind.COMPLETED,
                        response=response,
                    ),
                )
            ),
        )
    )
    from sagents.v2.model.wire_diagnostics import record_wire_request

    original_stream = provider.stream

    async def stream(request):
        await record_wire_request({
            "model": "model_1",
            "messages": [{"role": "user", "content": "hello", "authorization": "Bearer secret"}],
            "extra_body": {"api_key": "sk-wire-secret"},
        }, model="model_1", provider="test")
        async for event in original_stream(request):
            yield event

    setattr(provider, "stream", stream)

    async def resolve_session(run_id: str) -> str:
        assert run_id == "run_1"
        return "session_1"

    recording = RecordingModelProvider(
        cast(ModelProvider, provider),
        sink=sink,
        session_id_resolver=resolve_session,
        provider_metadata={"api_key": "sk-provider-secret"},
    )
    request = ModelRequest(
        request_id="request_1",
        run_id="run_1",
        model_binding="primary",
        messages=(
            ModelMessage(
                role="user",
                content=(TextBlock(text="hello"),),
                metadata={"authorization": "Bearer secret"},
            ),
        ),
    )

    events = [event async for event in recording.stream(request)]
    record = await sink.get_model_request(
        session_id="session_1", run_id="run_1", request_id="request_1"
    )

    assert events[-1].response == response
    assert record["format_version"] == "sage.model-diagnostics/v2"
    assert record["index"] == 0
    assert record["kind"] == "agent"
    assert record["metadata"]["api_key"] == "[REDACTED]"
    assert record["metadata"]["provider_id"] == "test"
    assert record["request"]["messages"][0]["authorization"] == "[REDACTED]"
    assert record["request"]["extra_body"]["api_key"] == "[REDACTED]"
    assert record["started_at"] <= record["first_token_at"]
    assert record["first_token_at"] <= record["completed_at"]
    assert record["ttfb_ms"] >= 0
    assert record["duration_ms"] >= record["ttfb_ms"]
    assert "provider" not in record
    assert "wire_request" not in record
    assert "provider_metadata" not in record["response"]
    assert record["response"]["usage"] == {
        "reported": True,
        "input_tokens": 10,
        "output_tokens": 5,
        "cached_input_tokens": 0,
        "reasoning_tokens": 0,
        "cost": None,
        "models": ["model_1"],
        "provider_usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_write_tokens": 1,
        },
    }
    assert await sink.list_model_requests(session_id="session_1") == (record,)
    request_paths = list(
        (tmp_path / "diagnostics/session_1/runs/run_1/llm_requests").glob("*.json")
    )
    assert len(request_paths) == 1
    assert request_paths[0].name.startswith("00000000_agent_")
    assert request_paths[0].name.endswith("Z.json")
    assert not (tmp_path / "diagnostics/journal.jsonl").exists()


def test_combined_model_patch_preserves_earliest_token_and_first_terminal_status():
    from sagents.v2.runtime.observability.evidence.capture import merge_model_patch

    first = "2026-01-01T00:00:01+00:00"
    later = "2026-01-01T00:00:02+00:00"
    completed_at = "2026-01-01T00:00:03+00:00"
    record = {"status": "started", "first_token_at": first}
    completion = {"status": "completed", "completed_at": completed_at, "first_token_at": later}
    assert merge_model_patch(record, completion)
    assert record == {**completion, "first_token_at": first}
    assert not merge_model_patch(record, {**completion, "status": "failed"})
    assert record["status"] == "completed"
    assert record["first_token_at"] == first

    terminal_without_token = {"status": "failed", "completed_at": completed_at}
    assert merge_model_patch(terminal_without_token, completion)
    assert terminal_without_token == {
        "status": "failed", "completed_at": completed_at, "first_token_at": later,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "closed", "failed_before_token"])
async def test_filesystem_model_timing_is_written_with_terminal_record(tmp_path, monkeypatch, outcome):
    sink = FilesystemDiagnosticSink(tmp_path)
    traces = _CapturingTraceSink()
    writes = []
    write_record = sink._write_record

    def observe_write(path, record):
        writes.append((record["status"], record.get("first_token_at")))
        write_record(path, record)

    monkeypatch.setattr(sink, "_write_record", observe_write)

    class Model:
        async def stream(self, request):
            if outcome != "failed_before_token":
                yield ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="answer")
            if outcome == "completed":
                yield ModelStreamEvent(
                    kind=ModelEventKind.COMPLETED, response=ModelResponse(response_id="resp", text="answer", finish_reason="stop"),
                )
            else:
                raise TimeoutError("interrupted")

    async def resolve_session(run_id):
        return "session_1"

    recording = RecordingModelProvider(
        cast(ModelProvider, Model()), sink=sink, trace_sink=traces, session_id_resolver=resolve_session,
    )
    request = ModelRequest(request_id="req", run_id="run_1", model_binding="primary", messages=())
    stream = recording.stream(request)
    if outcome == "closed":
        assert (await anext(stream)).delta == "answer"
        await stream.aclose()
    elif outcome == "completed":
        assert [event.kind async for event in stream] == [ModelEventKind.TEXT_DELTA, ModelEventKind.COMPLETED]
    else:
        with pytest.raises(TimeoutError, match="interrupted"):
            async for _ in stream:
                pass

    record = await sink.get_model_request(session_id="session_1", run_id="run_1", request_id="req")
    status = "completed" if outcome == "completed" else "failed"
    first_token_at = record.get("first_token_at")
    assert writes == [("started", None), (status, first_token_at)]
    assert [event.name for event in traces.ended[0].events] == (
        ["first_token", "first_text"] if outcome != "failed_before_token" else []
    )
    if outcome == "failed_before_token":
        assert first_token_at is None and "ttfb_ms" not in record
    else:
        assert record["started_at"] <= first_token_at <= record["completed_at"]
        assert 0 <= record["ttfb_ms"] <= record["duration_ms"]


@pytest.mark.asyncio
async def test_request_filenames_sort_by_start_order_and_include_kind(tmp_path):
    sink = FilesystemDiagnosticSink(tmp_path / "diagnostics")
    response = ModelResponse(
        response_id="response_1", text="done", finish_reason="stop"
    )
    requests = (
        ModelRequest(
            request_id="request_agent",
            run_id="run_1",
            model_binding="primary",
            messages=(ModelMessage(role="user", content=(TextBlock(text="one"),)),),
        ),
        ModelRequest(
            request_id="request_judge",
            run_id="run_1",
            model_binding="fast",
            messages=(ModelMessage(role="user", content=(TextBlock(text="two"),)),),
            metadata={"purpose": "continuation_judge"},
        ),
    )

    for request in requests:
        await sink.begin_model_request(
            session_id="session_1",
            request=request,
            provider={},
            wire_request={"model": "model_1", "messages": []},
        )
        await sink.complete_model_request(
            session_id="session_1", request=request, response=response
        )

    directory = tmp_path / "diagnostics/session_1/runs/run_1/llm_requests"
    names = [path.name for path in sorted(directory.glob("*.json"))]
    assert names[0].startswith("00000000_agent_")
    assert names[1].startswith("00000001_completion_judge_")
    assert [
        value["request_id"]
        for value in await sink.list_model_requests(session_id="session_1")
    ] == ["request_agent", "request_judge"]
    assert (
        await sink.get_model_request(
            session_id="session_1", run_id="run_1", request_id="request_judge"
        )
    )["kind"] == "completion_judge"


@pytest.mark.asyncio
async def test_colocated_sink_migrates_legacy_diagnostics_into_the_run(tmp_path):
    legacy_directory = tmp_path / "legacy/sessions/session_1/runs/run_1/requests"
    legacy_directory.mkdir(parents=True)
    legacy_record = {
        "format_version": "sage.model-diagnostics/v1",
        "status": "completed",
        "session_id": "session_1",
        "run_id": "run_1",
        "request_id": "legacy_request",
        "started_at": "2026-08-29T00:00:00+00:00",
        "request": {"model": "legacy_model"},
        "response": {"text": "legacy"},
    }
    (legacy_directory / "legacy_request.json").write_text(
        json.dumps(legacy_record), encoding="utf-8"
    )
    sink = FilesystemDiagnosticSink(
        tmp_path / "sessions", legacy_root=tmp_path / "legacy"
    )

    assert (
        await sink.get_model_request(
            session_id="session_1",
            run_id="run_1",
            request_id="legacy_request",
        )
    ) == legacy_record
    assert await sink.list_model_requests(session_id="session_1") == (legacy_record,)
    migrated = list(
        (tmp_path / "sessions/session_1/runs/run_1/llm_requests").glob("*.json")
    )
    assert len(migrated) == 1
    assert migrated[0].name.startswith("00000000_agent_")
    assert not legacy_directory.exists()
    assert not (tmp_path / "legacy").exists()


def test_diagnostics_root_has_no_session_store_metadata(tmp_path):
    sink = FilesystemDiagnosticSink(tmp_path / "diagnostics")
    assert sink.root.is_dir()
    assert not (sink.root / "store.json").exists()
    assert not (sink.root / "sessions" / "index.json").exists()


def test_structured_file_logs_share_schema_redact_errors_and_rotate(tmp_path):
    sink = FilesystemLogSink(
        tmp_path / "logs",
        max_bytes=1024,
        backup_count=20,
    )
    logger = StructuredLogger(sink, "test.agent").bind(
        session_id="session_1",
        run_id="run_1",
    )

    logger.info(
        "agent.run.started",
        "Agent started with Bearer top-secret",
        attributes={"api_key": "sk-secret-value", "attempt": 1},
    )
    try:
        raise ValueError("tool failed with sk-another-secret")
    except ValueError as exc:
        logger.exception(
            "tool.call.failed",
            "Tool execution failed",
            exc,
            tool_call_id="call_1",
        )
    for index in range(8):
        logger.info(
            "agent.step.completed",
            f"Step {index} completed " + ("x" * 220),
        )

    paths = sorted((tmp_path / "logs").glob("sage.jsonl*"))
    assert len(paths) >= 2
    assert sink.root.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in paths)
    rows = [
        json.loads(line)
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert all(value["format_version"] == "sage.log/v1" for value in rows)
    assert all(
        {"timestamp", "level", "event", "message", "component"} <= value.keys()
        for value in rows
    )
    serialized = json.dumps(rows)
    assert "top-secret" not in serialized
    assert "sk-secret-value" not in serialized
    failed = next(value for value in rows if value["event"] == "tool.call.failed")
    assert failed["level"] == LogLevel.ERROR.value
    assert failed["run_id"] == "run_1"
    assert failed["tool_call_id"] == "call_1"
    assert failed["error"]["type"] == "ValueError"


def test_structured_stdout_logs_share_schema_redact_and_respect_min_level():
    output = StringIO()
    sink = StdoutLogSink(stream="stdout", min_level=LogLevel.INFO, output=output)
    logger = StructuredLogger(sink, "test.agent").bind(
        session_id="session_1",
        run_id="run_1",
    )

    logger.debug("agent.debug", "should be filtered")
    logger.info(
        "agent.run.started",
        "Agent started with Bearer top-secret",
        attributes={"api_key": "sk-secret-value", "attempt": 1},
    )
    try:
        raise ValueError("tool failed with sk-another-secret")
    except ValueError as exc:
        logger.exception(
            "tool.call.failed",
            "Tool execution failed",
            exc,
            tool_call_id="call_1",
        )

    rows = [json.loads(line) for line in output.getvalue().splitlines() if line]
    assert [value["event"] for value in rows] == [
        "agent.run.started",
        "tool.call.failed",
    ]
    assert all(value["format_version"] == "sage.log/v1" for value in rows)
    serialized = json.dumps(rows)
    assert "top-secret" not in serialized
    assert "sk-secret-value" not in serialized
    assert rows[0]["run_id"] == "run_1"
    assert rows[1]["error"]["type"] == "ValueError"


def test_structured_log_context_adds_correlation_to_every_record():
    output = StringIO()
    sink = StdoutLogSink(output=output)
    logger = StructuredLogger(sink, "test.agent")

    with structured_log_context(correlation_id="http-request-1"):
        logger.info("agent.run.started", "Agent run started", run_id="run_1")

    row = json.loads(output.getvalue())
    assert row["correlation_id"] == "http-request-1"
    assert row["run_id"] == "run_1"


def test_stdout_log_sink_rejects_unknown_stream():
    with pytest.raises(ValueError, match="stdout"):
        StdoutLogSink(stream="file")


def test_stdout_log_sink_writes_text_console_lines():
    output = StringIO()
    sink = StdoutLogSink(
        stream="stdout", min_level=LogLevel.INFO, format="text", output=output
    )
    logger = StructuredLogger(sink, "test.agent").bind(
        run_id="run_1", correlation_id="request-1"
    )
    try:
        raise ValueError("failed\non next line")
    except ValueError as exc:
        logger.exception(
            "agui.run.failed",
            "AG-UI run failed",
            exc,
            attributes={"api_key": "sk-secret-value", "agent_id": "main"},
        )
    line = output.getvalue()
    assert '"format_version"' not in line
    assert " | ERROR    | test.agent | agui.run.failed | AG-UI run failed |" in line
    assert "run_id=run_1" in line
    assert "correlation_id=request-1" in line
    assert "agent_id=main" in line
    assert "stack_trace=" in line
    assert "\n" not in line.rstrip("\n")
    assert "sk-secret-value" not in line
    with pytest.raises(ValueError, match="format"):
        StdoutLogSink(format="yaml")


@pytest.mark.parametrize("plugin", ["local", "noop", "otlp", "langfuse", "phoenix"])
def test_observability_plugin_id_matches_official_registry(plugin):
    descriptor = builtin_extension_registry().get(f"sage.observability.{plugin}").descriptor
    assert {offer.capability for offer in descriptor.provides} == {"observability.provider"}


@pytest.mark.asyncio
async def test_stdout_logging_plugin_is_selectable_from_the_official_registry():
    from sagents.v2.runtime.extensions import (
        CapabilityRequirement,
        ExtensionHost,
        ExtensionScope,
        ExtensionScopeContext,
    )
    from sagents.v2.runtime.extensions.official import builtin_extension_registry

    host = ExtensionHost(builtin_extension_registry())
    plan = host.plan(
        (CapabilityRequirement(capability="observability.provider", api_version="2"),),
        selections={"observability.provider": "sage.observability.local"},
        configs={"sage.observability.local": {"log_stream": "stderr", "log_level": "warning"}},
        scope_overrides={"sage.observability.local": ExtensionScope.PROCESS},
    )
    handle = host.open_scope_sync(
        ExtensionScopeContext(scope=ExtensionScope.PROCESS, scope_id="test-stdout"),
        plan,
    )
    provider = handle.providers.require_unique("observability.provider")
    sink = provider.logs.outputs[0]
    assert isinstance(sink, StdoutLogSink)
    assert sink.stream == "stderr"
    assert sink.min_level == LogLevel.WARNING
    await handle.close()


class _CapturingTraceSink:
    format_version = "sage.trace/v1"

    def __init__(self) -> None:
        self.started = []
        self.events = []
        self.ended = []

    def start_span(self, span):
        self.started.append(span)

    def add_event(self, span_id, event):
        self.events.append((span_id, event))

    def end_span(self, span):
        self.ended.append(span)

    def close(self) -> None:
        return None


class _CapturingLogSink:
    format_version = "sage.log/v1"

    def __init__(self) -> None:
        self.records = []

    def write(self, record):
        self.records.append(record)

    def close(self) -> None:
        return None


def test_session_trace_id_is_stable_and_128_bit():
    from sagents.v2.runtime.observability import session_trace_id

    first = session_trace_id("session_1")
    assert first == session_trace_id("session_1")
    assert first != session_trace_id("session_2")
    assert len(first) == 32
    int(first, 16)


@pytest.mark.asyncio
async def test_resolve_root_session_id_walks_parent_chain():
    from sagents.v2.runtime.observability import resolve_root_session_id

    sessions = {
        "child": type("Session", (), {"parent_session_id": "mid"})(),
        "mid": type("Session", (), {"parent_session_id": "root"})(),
        "root": type("Session", (), {"parent_session_id": None})(),
    }

    async def get_session(session_id: str):
        return sessions[session_id]

    assert await resolve_root_session_id(get_session, "child") == "root"
    assert await resolve_root_session_id(get_session, "root") == "root"


def test_structured_tracer_nests_child_spans_on_the_active_trace():
    from sagents.v2.runtime.observability import (
        StructuredTracer,
        TraceKind,
        current_trace_context,
        session_trace_id,
    )

    sink = _CapturingTraceSink()
    parent = StructuredTracer(
        sink,
        "agent",
        trace_id=session_trace_id("session_1"),
    ).start_span("agent.run", kind=TraceKind.INTERNAL, session_id="session_1")
    assert current_trace_context() == (parent.span.trace_id, parent.span.span_id)
    child = StructuredTracer(sink, "model").start_span(
        "model.request",
        kind=TraceKind.CLIENT,
        session_id="session_1",
        trace_id=session_trace_id("session_1"),
    )
    child.end()
    parent.end()

    assert sink.started[0].name == "agent.run"
    assert sink.started[1].name == "model.request"
    assert sink.started[1].trace_id == sink.started[0].trace_id
    assert sink.started[1].parent_span_id == sink.started[0].span_id
    assert current_trace_context() is None


def test_nested_span_keeps_active_trace_when_child_session_differs():
    from sagents.v2.runtime.observability import (
        StructuredTracer,
        TraceKind,
        session_trace_id,
    )

    sink = _CapturingTraceSink()
    parent = StructuredTracer(
        sink,
        "agent",
        trace_id=session_trace_id("root"),
    ).start_span("agent.run", kind=TraceKind.INTERNAL, session_id="root")
    child = StructuredTracer(sink, "agent").start_span(
        "agent.run",
        kind=TraceKind.INTERNAL,
        session_id="forked",
        trace_id=session_trace_id("forked"),
    )
    child.end()
    parent.end()

    assert child.span.trace_id == parent.span.trace_id == session_trace_id("root")
    assert child.span.parent_span_id == parent.span.span_id
    assert child.span.session_id == "forked"


def test_structured_tracer_records_redacted_span_timing():
    from sagents.v2.runtime.observability import (
        StructuredTracer,
        TraceKind,
        TraceStatus,
    )

    sink = _CapturingTraceSink()
    tracer = StructuredTracer(sink, "test.agent").bind(session_id="session_1")
    span = tracer.start_span(
        "model.request",
        kind=TraceKind.CLIENT,
        run_id="run_1",
        request_id="request_1",
        attributes={"api_key": "sk-secret-value"},
    )
    span.add_event("first_token")
    span.end(TraceStatus.OK, attributes={"ttfb_ms": 12.5, "duration_ms": 40.0})

    assert len(sink.started) == 1
    assert sink.started[0].attributes["api_key"] == "[REDACTED]"
    assert sink.events[0][1].name == "first_token"
    ended = sink.ended[0]
    assert ended.status is TraceStatus.OK
    assert ended.attributes["ttfb_ms"] == 12.5
    assert ended.attributes["duration_ms"] == 40.0
    assert ended.attributes["component"] == "test.agent"
    assert ended.run_id == "run_1"


@pytest.mark.asyncio
async def test_recording_provider_emits_model_request_spans(tmp_path):
    from sagents.v2.runtime.observability import TraceStatus
    from sagents.v2.runtime.observability.plugins.filesystem import FilesystemDiagnosticSink

    sink = FilesystemDiagnosticSink(tmp_path / "diagnostics")
    traces = _CapturingTraceSink()
    response = ModelResponse(
        response_id="response_1", text="done", finish_reason="stop"
    )
    provider = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="done"),
                    ModelStreamEvent(
                        kind=ModelEventKind.COMPLETED,
                        response=response,
                    ),
                )
            ),
        )
    )

    async def resolve_session(run_id: str) -> str:
        return "session_1"

    recording = RecordingModelProvider(
        cast(ModelProvider, provider),
        sink=sink,
        trace_sink=traces,
        session_id_resolver=resolve_session,
        provider_metadata={"purpose": "agent"},
    )
    request = ModelRequest(
        request_id="request_1",
        run_id="run_1",
        model_binding="primary",
        messages=(ModelMessage(role="user", content=(TextBlock(text="hello"),)),),
    )
    [event async for event in recording.stream(request)]


    assert traces.started[0].name == "model.request"
    assert len(traces.started[0].trace_id) == 32
    assert traces.started[0].parent_span_id is None
    assert traces.events[0][1].name == "first_token"
    ended = traces.ended[0]
    assert ended.status is TraceStatus.OK
    assert ended.attributes["ttfb_ms"] >= 0
    assert ended.attributes["duration_ms"] >= ended.attributes["ttfb_ms"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("delta", "final_text"), [("done", "done"), (None, "done"), (" \n", " \n")])
async def test_recording_provider_emits_model_request_logs(tmp_path, delta, final_text):
    from sagents.v2.model.middleware.recording import bind_model_trace_session
    from sagents.v2.runtime.observability.plugins.filesystem import FilesystemDiagnosticSink

    sink = FilesystemDiagnosticSink(tmp_path / "diagnostics")
    logs = _CapturingLogSink()
    response = ModelResponse(
        response_id="response_1", text=final_text, finish_reason="stop"
    )
    provider = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    *((ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta=delta),) if delta is not None else ()),
                    ModelStreamEvent(
                        kind=ModelEventKind.COMPLETED,
                        response=response,
                    ),
                )
            ),
        )
    )

    async def resolve_session(run_id: str) -> str:
        return "session_1"

    recording = RecordingModelProvider(
        cast(ModelProvider, provider),
        sink=sink,
        log_sink=logs,
        session_id_resolver=resolve_session,
        provider_metadata={"agent_id": "main", "purpose": "agent"},
    )
    request = ModelRequest(
        request_id="request_1",
        run_id="run_1",
        model_binding="primary",
        messages=(ModelMessage(role="user", content=(TextBlock(text="hello"),)),),
    )
    with bind_model_trace_session("other_run", "other_session"):
        [event async for event in recording.stream(request)]
    assert all(record.session_id == "session_1" for record in logs.records)
    events = [record.event for record in logs.records]
    if not final_text.strip():
        assert events == ["model.request.started", "model.request.completed"]
        assert logs.records[-1].attributes["first_text_at"] is None
        return
    assert events == ["model.request.started", "model.first_text", "model.request.completed"]
    first_text = logs.records[1]
    assert first_text.attributes["first_text_ms"] >= 0
    assert "text" not in first_text.attributes
    completed = logs.records[2]
    assert completed.session_id == "session_1"
    assert completed.run_id == "run_1"
    assert completed.request_id == "request_1"
    assert completed.attributes["model_binding"] == "primary"
    assert completed.attributes["agent_id"] == "main"
    assert completed.attributes["duration_ms"] >= 0
    assert completed.attributes["first_text_ms"] == first_text.attributes["first_text_ms"]
    assert completed.attributes["first_text_at"] == first_text.attributes["first_text_at"]
    if delta is None:
        assert completed.attributes["ttfb_ms"] is None


@pytest.mark.asyncio
async def test_trace_noop_plugin_is_the_default_official_sink():
    from sagents.v2.runtime.extensions import (
        CapabilityRequirement,
        ExtensionHost,
        ExtensionScope,
        ExtensionScopeContext,
    )
    from sagents.v2.runtime.extensions.official import builtin_extension_registry
    from sagents.v2.runtime.observability.plugins.otlp import otel_available

    registry = builtin_extension_registry()
    otlp = registry.get("sage.observability.otlp").descriptor
    host = ExtensionHost(registry)
    plan = host.plan(
        (
            CapabilityRequirement(
                capability="observability.provider", api_version="2"
            ),
        ),
        selections={"observability.provider": "sage.observability.noop"},
        scope_overrides={"sage.observability.noop": ExtensionScope.PROCESS},
    )
    handle = host.open_scope_sync(
        ExtensionScopeContext(scope=ExtensionScope.PROCESS, scope_id="test-trace"),
        plan,
    )
    sink = handle.providers.require_unique("observability.provider").traces
    assert isinstance(sink, NoopTraceSink)
    assert otlp.availability.available is otel_available()
    await handle.close()


@pytest.mark.asyncio
async def test_otlp_trace_sink_maps_spans_when_sdk_is_installed():
    from sagents.v2.runtime.observability.plugins.otlp import otel_available

    if not otel_available():
        pytest.skip("optional opentelemetry packages are not installed")

    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from sagents.v2.runtime.observability import StructuredTracer, TraceKind, TraceStatus

    exporter = InMemorySpanExporter()
    sink = OtlpTraceSink(
        endpoint="http://127.0.0.1:4317",
        service_name="sage-test",
        exporter=exporter,
    )
    tracer = StructuredTracer(sink, "test.otlp")
    span = tracer.start_span(
        "model.request",
        kind=TraceKind.CLIENT,
        session_id="session_1",
        attributes={"api_key": "sk-secret-value"},
    )
    span.add_event("first_token")
    span.end(TraceStatus.OK, attributes={"duration_ms": 8.0})
    sink.close()

    exported = exporter.get_finished_spans()
    assert len(exported) == 1
    assert exported[0].name == "model.request"
    assert cast('Mapping[str, str | bool | int | float | Sequence[str] | Sequence[bool] | Sequence[int] | Sequence[float]]', exported[0].attributes)["api_key"] == "[REDACTED]"
    assert cast('Mapping[str, str | bool | int | float | Sequence[str] | Sequence[bool] | Sequence[int] | Sequence[float]]', exported[0].attributes)["duration_ms"] == 8.0
    assert cast('Mapping[str, str | bool | int | float | Sequence[str] | Sequence[bool] | Sequence[int] | Sequence[float]]', exported[0].attributes)["session_id"] == "session_1"


@pytest.mark.asyncio
async def test_interrupted_driver_observes_the_recovered_segment(monkeypatch):
    from sagents.v2.agent.observed import ObservedRunDriver
    from sagents.v2.tool.plugins.ephemeral import InMemoryToolCatalog, InMemoryToolExecutor
    from tests.sagents.v2.test_agent_loop_matrix import CONTEXT, completed, setup_loop

    runtime, handle, initial, _ = await setup_loop(ScriptedModelProvider(()))

    async def stop_before_inference(run, *args, **kwargs):
        return run

    monkeypatch.setattr(initial, "_drive", stop_before_inference)
    assert (await initial.execute(handle.run_id, CONTEXT)).state == RunState.RUNNING

    traces, logs = _CapturingTraceSink(), _CapturingLogSink()
    recovered = ObservedRunDriver(
        runtime=runtime,
        model=ScriptedModelProvider((ScriptedModelStep(events=(completed("recovered"),)),)),
        tool_catalog=InMemoryToolCatalog(()),
        tool_executor=InMemoryToolExecutor({}, {}),
        log_sink=logs,
        trace_sink=traces,
    )
    result = await recovered.recover_interrupted(handle.run_id, CONTEXT)
    assert result is not None and result.state == RunState.COMPLETED
    segments = [span for span in traces.ended if span.name == "agent.run"]
    assert len(segments) == 1 and segments[0].attributes["resumed"] is True
    assert [record.event for record in logs.records if record.event.startswith("agent.run.")] == [
        "agent.run.started", "agent.run.completed",
    ]


@pytest.mark.asyncio
async def test_loop_emits_execution_scoped_run_model_and_tool_spans(monkeypatch):

    from tests.sagents.v2.test_agent_loop_matrix import (
        CONTEXT,
        completed,
        setup_loop,
        tool_call,
    )

    traces = _CapturingTraceSink()
    logs = _CapturingLogSink()

    async def resolve_session(run_id: str) -> str:
        pytest.fail("model trace must reuse the current Run's session identity")

    inner = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("the answer is 42"),)),
        )
    )
    model = RecordingModelProvider(
        cast(ModelProvider, inner),
        sink=NoopDiagnosticSink(),
        trace_sink=traces,
        session_id_resolver=resolve_session,
    )
    _, handle, loop, executor = await setup_loop(model, trace_sink=traces, log_sink=logs)
    response_state_calls = 0
    state_after_response = loop.engine._state_after_model_response

    def count_response_state(*args, **kwargs):
        nonlocal response_state_calls
        response_state_calls += 1
        return state_after_response(*args, **kwargs)

    monkeypatch.setattr(loop.engine, "_state_after_model_response", count_response_state)
    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state.value == "completed"
    assert response_state_calls == 2
    assert len(executor.calls) == 1
    names = [span.name for span in traces.started]
    assert names.count("agent.run") == 1
    assert names.count("model.request") == 2
    assert names.count("tool.call") == 1
    by_name = {
        span.name: span for span in traces.started if span.name != "model.request"
    }
    model_spans = [span for span in traces.started if span.name == "model.request"]
    run_span = by_name["agent.run"]
    tool_span = by_name["tool.call"]
    expected_trace = run_span.trace_id
    assert run_span.parent_span_id is None
    assert run_span.trace_id == expected_trace
    assert {span.trace_id for span in traces.started} == {expected_trace}
    assert all(span.parent_span_id == run_span.span_id for span in model_spans)
    assert all(span.session_id == run_span.session_id for span in model_spans)
    assert tool_span.parent_span_id == run_span.span_id
    assert run_span.attributes["user_input"] == "do task"
    assert tool_span.attributes["tool_name"] == "read_value"
    ended_run = next(span for span in traces.ended if span.name == "agent.run")
    assert ended_run.attributes["run_state"] == "completed"
    assert "framework_phases" not in ended_run.attributes
    phases = next(
        record.attributes["framework_phases"] for record in logs.records
        if record.event == "agent.run.completed"
    )
    for phase in ("model_request_prepare_wall", "model_response_checkpoint_wall", "model_observation_finalize"):
        assert phases[phase]["count"] == 2
        assert phases[phase]["duration_ms"] >= 0
    assert phases["tool_result_settlement_wall"]["count"] == 1


@pytest.mark.asyncio
async def test_loop_emits_model_and_tool_logs():

    from tests.sagents.v2.test_agent_loop_matrix import (
        CONTEXT,
        completed,
        setup_loop,
        tool_call,
    )

    logs = _CapturingLogSink()
    runtime_holder = {}

    async def resolve_session(run_id: str) -> str:
        return (await runtime_holder["runtime"].get_run(run_id)).session_id

    inner = ScriptedModelProvider(
        (
            ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
            ScriptedModelStep(events=(completed("the answer is 42"),)),
        )
    )
    model = RecordingModelProvider(
        cast(ModelProvider, inner),
        sink=NoopDiagnosticSink(),
        log_sink=logs,
        session_id_resolver=resolve_session,
    )
    runtime, handle, loop, executor = await setup_loop(model, log_sink=logs)
    runtime_holder["runtime"] = runtime
    result = await loop.execute(handle.run_id, CONTEXT)

    assert result.state.value == "completed"
    assert len(executor.calls) == 1
    events = [record.event for record in logs.records]
    assert events.count("agent.run.started") == 1
    assert events.count("agent.run.completed") == 1
    assert events.count("model.request.started") == 2
    assert events.count("model.request.completed") == 2
    assert events.count("tool.call.started") == 1
    assert events.count("tool.call.completed") == 1
    tool_started = next(
        record for record in logs.records if record.event == "tool.call.started"
    )
    assert tool_started.session_id == handle.session_id
    assert tool_started.run_id == handle.run_id
    assert tool_started.attributes["tool_name"] == "read_value"
    assert "arguments" not in tool_started.attributes
    tool_completed = next(
        record for record in logs.records if record.event == "tool.call.completed"
    )
    assert "result" not in tool_completed.attributes
    preparations = [record for record in logs.records if record.event == "agent.preparation.completed"]
    assert {record.attributes["phase"] for record in preparations} >= {
        "history", "tool_selection", "model_request", "context_projection"}
    assert all(record.run_id == handle.run_id for record in preparations)
    assert all(record.attributes["duration_ms"] >= 0 for record in preparations)
    commits = [record for record in logs.records if record.event == "agent.state.commit"]
    assert commits
    assert all(record.attributes["outcome"] == "completed" for record in commits)
    assert all(record.attributes["duration_ms"] >= 0 for record in commits)
    assert any("tool.call.dispatching" in record.attributes["event_types"] for record in commits)
    assert all(record.level == LogLevel.DEBUG for record in (*preparations, *commits))


@pytest.mark.asyncio
async def test_tool_result_failure_is_logged_as_error_without_result_payload():
    from sagents.v2.tool.contracts import ToolExecutionResult
    from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo

    from tests.sagents.v2.test_agent_loop_matrix import (
        CONTEXT,
        completed,
        setup_loop,
        tool_call,
    )

    logs = _CapturingLogSink()
    runtime_holder = {}

    async def resolve_session(run_id: str) -> str:
        return (await runtime_holder["runtime"].get_run(run_id)).session_id

    async def failed_tool(call, _context):
        return ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            error=RuntimeErrorInfo(
                code="tool.failed",
                category=ErrorCategory.PROVIDER_PERMANENT,
                message="private result body",
            ),
        )

    model = RecordingModelProvider(
        cast(ModelProvider, ScriptedModelProvider(
            (
                ScriptedModelStep(events=(completed("", calls=(tool_call(),)),)),
                ScriptedModelStep(events=(completed("handled"),)),
            )
        )),
        sink=NoopDiagnosticSink(),
        log_sink=logs,
        session_id_resolver=resolve_session,
    )
    runtime, handle, loop, _executor = await setup_loop(
        model,
        handlers={"read_value": failed_tool, "write_value": failed_tool},
        log_sink=logs,
    )
    runtime_holder["runtime"] = runtime

    await loop.execute(handle.run_id, CONTEXT)

    failed = next(
        record for record in logs.records if record.event == "tool.call.failed"
    )
    assert failed.level == LogLevel.ERROR
    assert failed.attributes == {"tool_name": "read_value", "error_code": "tool.failed"}
    assert "private result body" not in json.dumps(failed.model_dump(mode="json"))


@pytest.mark.asyncio
async def test_forked_child_run_joins_parent_execution_trace():
    from sagents.v2.agent.multi_agent import (
        AgentDescriptor,
        DelegationTask,
        WorkspaceSharingPolicy,
    )
    from sagents.v2.agent.multi_agent.executors import LoopChildRunExecutor
    from sagents.v2.context import DefaultContextAssembler
    from sagents.v2.contracts.commands import InputItem, StartRun
    from sagents.v2.contracts.principals import (
        ActorRef,
        PrincipalType,
        RequestContext,
    )
    from sagents.v2.testing.runtime import ephemeral_runtime
    from sagents.v2.tool import (
        InMemoryToolCatalog,
        InMemoryToolExecutor,
        ToolCall,
        ToolExecutionResult,
    )

    traces = _CapturingTraceSink()
    context = RequestContext(
        actor=ActorRef(
            principal_id="leader",
            principal_type=PrincipalType.AGENT,
            scopes=cast('tuple[str, ...]', frozenset({"agent.delegate"})),
        )
    )
    runtime = ephemeral_runtime()
    parent = await runtime.start_run(
        StartRun(
            agent_id="leader",
            input=(InputItem(role="user", content=(TextBlock(text="root"),)),),
            resolved_spec_hash="sha256:parent",
            idempotency_key="parent_trace",
        ),
        context,
    )
    await runtime.start_execution(
        run_id=parent.run_id,
        expected_revision=0,
        context=context,
        idempotency_key="parent_trace_execute",
    )

    async def resolve_session(run_id: str) -> str:
        return (await runtime.get_run(run_id)).session_id

    def child_loop(descriptor, run_id):
        del run_id
        inner = ScriptedModelProvider(
            (
                ScriptedModelStep(
                    events=(
                        ModelStreamEvent(
                            kind=ModelEventKind.COMPLETED,
                            response=ModelResponse(
                                response_id="child_done",
                                text="child done",
                                finish_reason="stop",
                            ),
                        ),
                    )
                ),
            )
        )
        from sagents.v2.agent.observed import ObservedRunDriver

        return ObservedRunDriver(
            runtime=runtime,
            model=RecordingModelProvider(
                cast(ModelProvider, inner),
                sink=NoopDiagnosticSink(),
                trace_sink=traces,
                session_id_resolver=resolve_session,
            ),
            tool_catalog=InMemoryToolCatalog(()),
            tool_executor=InMemoryToolExecutor({}, {}),
            context_assembler=DefaultContextAssembler(
                developer_instructions=descriptor.instructions
            ),
            trace_sink=traces,
        )

    executor = LoopChildRunExecutor(
        runtime=runtime,
        loop_factory=child_loop,
        resolved_spec_hash="sha256:children",
    )
    from sagents.v2.agent.observed import ObservedRunDriver

    parent_loop = ObservedRunDriver(
        runtime=runtime,
        model=ScriptedModelProvider(()),
        tool_catalog=InMemoryToolCatalog(()),
        tool_executor=InMemoryToolExecutor({}, {}),
        trace_sink=traces,
    )

    async def parent_body(run_id, request_context):
        run = await runtime.get_run(run_id)

        async def tool_body(
            run, call, request_context, turn_id, step_id=None, state=None
        ):
            del call, turn_id, step_id, state
            result = await executor.run_child(
                AgentDescriptor(
                    agent_id="member",
                    name="Member",
                    description="General expert",
                    instructions="Be exact.",
                ),
                DelegationTask(
                    task_id="task_1",
                    agent_id="member",
                    task_name="Task 1",
                    original_task="root",
                    content="work 1",
                ),
                parent_run_id=run.run_id,
                workspace_policy=WorkspaceSharingPolicy.SHARED_PARENT,
                context=request_context,
            )
            text = cast(TextBlock, result.content[0]).text if result.content else str(result.outcome)
            return run, ToolExecutionResult(
                tool_call_id="call_delegate",
                operation_id="op_delegate",
                content=(TextBlock(text=text),),
            )

        run, _ = await parent_loop._observe_tool_call(
            run,
            ToolCall(
                tool_call_id="call_delegate",
                tool_name="sys_delegate_task",
                arguments={"tasks": [{"agent_id": "member", "content": "work 1"}]},
                operation_id="op_delegate",
                idempotency_key="delegate_1",
                owner_run_id=run.run_id,
            ),
            request_context,
            "turn_1",
            body=tool_body,
        )
        return run

    snapshot = await parent_loop._observe_run(
        await runtime.get_run(parent.run_id),
        await runtime.session_store.get_start_command(parent.run_id),
        context, resumed=False, body=parent_body
    )
    child_runs = [span for span in traces.started if span.name == "agent.run"]
    assert snapshot.session_id == parent.session_id
    assert len(child_runs) == 2
    parent_run, child_run = child_runs
    tool_span = next(span for span in traces.started if span.name == "tool.call")
    model_span = next(span for span in traces.started if span.name == "model.request")
    expected_trace = parent_run.trace_id
    assert parent_run.parent_span_id is None
    assert {span.trace_id for span in traces.started} == {expected_trace}
    assert child_run.session_id != parent.session_id
    assert child_run.attributes["root_session_id"] == parent.session_id
    assert child_run.attributes["parent_session_id"] == parent.session_id
    assert child_run.parent_span_id == tool_span.span_id
    assert tool_span.parent_span_id == parent_run.span_id
    assert model_span.parent_span_id == child_run.span_id
    assert model_span.trace_id == expected_trace


@pytest.mark.parametrize('name', ['ownership_session_token', 'sessionToken', 'access_token', 'apiKey'])
def test_diagnostics_redact_ownership_and_embedded_credentials_without_hiding_usage(name):
    from sagents.v2.runtime.observability.log_format import redact_log_value
    value = {
        name: 'dummy-private-value',
        'arguments': json.dumps({name:'dummy-private-value','item_id':'candidate','run_id':'v3'}),
        'runtime_context': f'<{name}>dummy-private-value</{name}>',
        'error': f'provider rejected {name}="dummy-private-value"',
        'input_tokens':111631,
        'source_digest':'sha256:'+'a'*64,
    }
    result=FilesystemDiagnosticSink._redact(value)
    assert result == redact_log_value(value)
    assert 'dummy-private-value' not in json.dumps(result)
    assert result['input_tokens']==111631 and result['source_digest']==value['source_digest']
    assert json.loads(result['arguments'])['item_id']=='candidate'
    assert value[name]=='dummy-private-value'


@pytest.mark.asyncio
@pytest.mark.parametrize("preserved", [True, False])
async def test_fibre_reply_policy_uses_last_wire_instructions_only(preserved):
    from sagents.v2.model import ModelToolDefinition
    from sagents.v2.model.wire_diagnostics import record_wire_request
    from sagents.v2.prompt_i18n import prompt_text

    rule = prompt_text("fibre_first_reply", "zh")
    traces = _CapturingTraceSink()

    class Provider:
        async def stream(self, request):
            # A compatibility retry can replace the first payload.
            await record_wire_request({"system": rule}, model="m", provider="test")
            await record_wire_request(
                {
                    "messages": [
                        {
                            "role": "system",
                            "content": [
                                {"type": "text", "text": rule if preserved else "short"}
                            ],
                        },
                        {"role": "user", "content": rule},
                    ]
                },
                model="m",
                provider="test",
            )
            yield ModelStreamEvent(
                kind=ModelEventKind.REASONING_DELTA, delta="thinking"
            )
            yield ModelStreamEvent(kind=ModelEventKind.TEXT_DELTA, delta="answer")
            yield ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="r", text="answer", finish_reason="stop"
                ),
            )

    async def session(_):
        return "s"

    recording = RecordingModelProvider(
        cast(ModelProvider, Provider()),
        sink=NoopDiagnosticSink(),
        trace_sink=traces,
        session_id_resolver=session,
    )
    request = ModelRequest(
        request_id="req",
        run_id="run",
        model_binding="primary",
        messages=(
            ModelMessage(role="system", content=(TextBlock(text=rule),)),
            ModelMessage(
                role="developer", content=(TextBlock(text="other instructions"),)
            ),
        ),
        tools=(
            ModelToolDefinition(
                name="sys_spawn_agent", description="spawn", input_schema={}
            ),
        ),
    )
    _ = [event async for event in recording.stream(request)]
    attrs = traces.ended[0].attributes
    assert attrs["sage.fibre.first_reply.assembled"] is True
    assert attrs["sage.fibre.first_reply.wire"] is preserved
    assert attrs["sage.fibre.missing_instruction_blocks"] == (1 if preserved else 2)
    assert attrs["first_text_ms"] >= attrs["ttfb_ms"]
