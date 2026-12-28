

from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.model.contracts import ModelEventKind
    from typing import Mapping, Sequence

from sagents.v2.model.provider import ModelProvider
import asyncio
import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from sagents.v2.runtime.observability.plugins.external.diagnostics import ExternalDiagnostics
from sagents.v2.model.contracts import ModelRequest, ModelStreamEvent, ModelResponse
from sagents.v2.model.middleware.recording import RecordingModelProvider
from sagents.v2.model.wire_diagnostics import record_wire_event
from sagents.v2.runtime.observability.plugins.phoenix import PhoenixTraceSink


@pytest.mark.asyncio
async def test_long_wire_stream_only_exports_one_native_model_span():
    exporter = InMemorySpanExporter()
    trace = PhoenixTraceSink(endpoint='http://unused/v1/traces', exporter=exporter, content_mode='raw')
    source = ExternalDiagnostics(capture_mode='raw', backend='phoenix', query_url='http://phoenix')
    source.bind_trace_sink(trace)
    gate, streamed = asyncio.Event(), asyncio.Event()
    async def session(_): return 's'
    class Provider:
        async def stream(self, request):
            for i in range(80):
                record_wire_event({'i': i, 'value': '中' * 2000})
                yield ModelStreamEvent(kind=cast('ModelEventKind', 'text_delta'), delta=str(i))
            streamed.set()
            await gate.wait()
            yield ModelStreamEvent(kind=cast('ModelEventKind', 'completed'), response=ModelResponse(response_id='response', text='done', finish_reason='stop'))
    provider = RecordingModelProvider(cast(ModelProvider, Provider()), sink=source, trace_sink=trace, session_id_resolver=session)
    task = asyncio.create_task(_consume(provider, ModelRequest(request_id='request', run_id='r', model_binding='main', messages=())))
    try:
        await asyncio.wait_for(streamed.wait(), 3)
        assert not task.done()
        assert not exporter.get_finished_spans()
        gate.set()
        events = await task
        assert len(events) == 81
        spans = exporter.get_finished_spans()
        assert [s.name for s in spans] == ['model.request']
        assert json.loads(spans[0].attributes['output.value'])['text'] == 'done'
    finally:
        gate.set()
        await task
        await source.close()
        trace.close()


async def _consume(provider, request):
    return [event async for event in provider.stream(request)]


def test_transport_counts_active_queued_and_inflight_bytes():
    import threading
    class SlowExporter(InMemorySpanExporter):
        def __init__(self):
            super().__init__()
            self.entered, self.release = threading.Event(), threading.Event()
        def export(self, spans):
            self.entered.set()
            self.release.wait(2)
            return super().export(spans)
    exporter = SlowExporter()
    trace = PhoenixTraceSink(endpoint='http://unused/v1/traces', exporter=exporter,
                             content_mode='raw', max_retained_bytes=32 * 1024)
    try:
        from sagents.v2.runtime.observability.contracts import TraceSpan
        from uuid import uuid4
        def start():
            span = TraceSpan(trace_id=uuid4().hex, span_id=uuid4().hex[:16], name='large', attributes={'data':'x' * 1000})
            trace.start_span(span)
            return span
        first = start()
        worker = threading.Thread(target=lambda: trace.end_span(first))
        worker.start()
        assert exporter.entered.wait(1)
        others = [start() for _ in range(20)]
        stats = trace.statistics()
        assert 0 < stats['retained_bytes'] <= 32 * 1024
        assert stats['dropped_spans'] > 0
        exporter.release.set()
        worker.join()
        for span in others:
            trace.end_span(span)
    finally:
        exporter.release.set()
        trace.close()
    assert trace.statistics()['retained_bytes'] == 0


def test_oversized_raw_input_is_rejected_before_encoding(monkeypatch):
    from sagents.v2.runtime.observability.contracts import TraceSpan
    from uuid import uuid4
    exporter = InMemorySpanExporter()
    trace = PhoenixTraceSink(endpoint='http://unused/v1/traces', exporter=exporter,
                             content_mode='raw', max_retained_bytes=8192)
    calls = []
    original = trace._attributes
    def encode(span):
        calls.append(span.span_id)
        return original(span)
    monkeypatch.setattr(trace, '_attributes', encode)
    span = TraceSpan(trace_id=uuid4().hex, span_id=uuid4().hex[:16], name='huge', attributes={'input':'x' * 5_000_000})
    try:
        trace.start_span(span)
        assert calls == []
        assert trace.statistics()['dropped_spans'] == 1
        assert trace.statistics()['retained_bytes'] == 0
    finally:
        trace.close()


def test_error_content_obeys_byte_budget_and_marks_incomplete():
    from sagents.v2.contracts.common import utc_now
    from sagents.v2.runtime.observability.contracts import TraceSpan, TraceStatus, LogError
    from uuid import uuid4
    exporter = InMemorySpanExporter()
    trace = PhoenixTraceSink(endpoint='http://unused/v1/traces', exporter=exporter,
                             content_mode='raw', max_retained_bytes=8192)
    span = TraceSpan(trace_id=uuid4().hex, span_id=uuid4().hex[:16], name='error', status=TraceStatus.ERROR,
                     error=LogError(type='RuntimeError', message='x'*1_000_000, stack_trace='y'*1_000_000), end_time=utc_now())
    try:
        trace.start_span(span)
        trace.end_span(span)
        exported = exporter.get_finished_spans()[0]
        assert exported.status.status_code.name == 'ERROR'
        assert cast('Mapping[str, str | bool | int | float | Sequence[str] | Sequence[bool] | Sequence[int] | Sequence[float]]', exported.attributes)['sage.content.incomplete'] is True
        assert exported.status.description is None
        assert not any('exception.message' in cast('dict[str, Any]', event.attributes) for event in exported.events)
        assert trace.statistics()['retained_bytes'] == 0
    finally:
        trace.close()


def test_event_end_race_cannot_retain_finished_span_bytes(monkeypatch):
    import threading
    from sagents.v2.runtime.observability.contracts import TraceSpan, TraceEvent
    from uuid import uuid4
    exporter = InMemorySpanExporter()
    trace = PhoenixTraceSink(endpoint='http://unused/v1/traces', exporter=exporter, content_mode='raw', max_retained_bytes=8192)
    span = TraceSpan(trace_id=uuid4().hex, span_id=uuid4().hex[:16], name='race')
    trace.start_span(span)
    entered, release, ending = threading.Event(), threading.Event(), threading.Event()
    original = trace._trace_value
    def gated(value):
        if isinstance(value, dict) and 'race_event' in value:
            entered.set()
            release.wait(2)
        return original(value)
    monkeypatch.setattr(trace, '_trace_value', gated)
    event_worker = threading.Thread(target=lambda: trace.add_event(span.span_id, TraceEvent(name='race', attributes={'race_event':'x'*100})))
    def end():
        ending.set()
        trace.end_span(span)
    end_worker = threading.Thread(target=end)
    try:
        event_worker.start()
        assert entered.wait(1)
        end_worker.start()
        assert ending.wait(1)
        end_worker.join(.05)
        release.set()
        event_worker.join(2)
        end_worker.join(2)
        assert not event_worker.is_alive() and not end_worker.is_alive()
        assert trace.statistics()['active_spans'] == trace.statistics()['retained_bytes'] == 0
    finally:
        release.set()
        event_worker.join(2)
        end_worker.join(2)
        trace.close()
    assert trace.statistics()['retained_bytes'] == 0


@pytest.mark.parametrize('backend', ['otlp', 'phoenix'])
@pytest.mark.parametrize('operation', ['start', 'event', 'finish'])
def test_raw_json_escape_expansion_is_bounded_before_encoding(backend, operation):
    import tracemalloc
    from uuid import uuid4
    from sagents.v2.runtime.observability.contracts import TraceSpan, TraceEvent
    from sagents.v2.runtime.observability.plugins._shared.otlp_transport import OtlpTraceTransport
    exporter = InMemorySpanExporter()
    options: dict[str, Any] = dict(exporter=exporter, content_mode='raw', max_retained_bytes=8 * 1024 * 1024)
    trace = (PhoenixTraceSink(endpoint='http://unused/v1/traces', **options) if backend == 'phoenix'
             else OtlpTraceTransport(**options))
    payload = {'input': '\0' * 2_000_000}
    span = TraceSpan(trace_id=uuid4().hex, span_id=uuid4().hex[:16], name='model.request')
    if operation != 'start':
        trace.start_span(span)
    event = TraceEvent(name='escaped', attributes={'nested':payload})
    try:
        tracemalloc.start()
        if operation == 'start':
            span = span.model_copy(update={'attributes':payload})
            trace.start_span(span)
        elif operation == 'event':
            trace.add_event(span.span_id, event)
        else:
            span = span.model_copy(update={'attributes':payload})
        trace.end_span(span)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert peak < 8 * 1024 * 1024
        spans = exporter.get_finished_spans()
        assert trace.statistics()['dropped_spans'] or cast('Mapping[str, str | bool | int | float | Sequence[str] | Sequence[bool] | Sequence[int] | Sequence[float]]', spans[0].attributes)['sage.content.incomplete']
        assert trace.statistics()['retained_bytes'] == 0
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        trace.close()


def test_unknown_raw_values_are_refused_before_custom_conversion():
    from uuid import uuid4
    from sagents.v2.runtime.observability.contracts import TraceSpan
    class ExpandingObject:
        def __str__(self):
            raise AssertionError('must not invoke unknown __str__')
        def model_dump(self, **options):
            raise AssertionError('must not invoke unknown model_dump')
    value = ExpandingObject()
    exporter = InMemorySpanExporter()
    trace = PhoenixTraceSink(endpoint='http://unused/v1/traces', exporter=exporter, content_mode='raw')
    try:
        span = TraceSpan(trace_id=uuid4().hex, span_id=uuid4().hex[:16], name='unknown', attributes={'value':value})
        trace.start_span(span)
        assert trace.statistics()['dropped_spans'] == 1 and not exporter.get_finished_spans()
    finally:
        trace.close()


def test_raw_pydantic_extensions_survive_without_custom_serializers():
    from pydantic import BaseModel, ConfigDict
    from sagents.v2.runtime.observability.evidence.raw import (
        raw_trace_value,
        json_working_size,
    )
    class WireEvent(BaseModel):
        model_config = ConfigDict(extra='allow')
        kind: str
        def model_dump(self, **options):
            raise AssertionError('admission must not execute custom serializers')
    event = WireEvent.model_validate(dict(kind='delta', provider_extension={'text':'原文\0'}))
    expected = {'kind':'delta', 'provider_extension':{'text':'原文\0'}}
    assert json_working_size(event, 4096) < 4096
    assert raw_trace_value(event) == expected


@pytest.mark.parametrize("text", ["first\nsecond\r\t", "".join(map(chr, range(32))), '中文"\\\n'])
def test_raw_json_working_size_preserves_escape_budget(text):
    from sagents.v2.runtime.observability.evidence.raw import json_working_size

    encoded = json.dumps(text, ensure_ascii=False)
    expected = len(encoded) if text.isascii() else 4 * (len(encoded) - 2) + 2
    assert json_working_size(text, 4096) == expected


def test_many_pydantic_extras_are_preflighted_without_merging(monkeypatch):
    import tracemalloc
    from pydantic import BaseModel, ConfigDict
    import sagents.v2.runtime.observability.evidence.raw as raw
    class Event(BaseModel):
        model_config = ConfigDict(extra='allow')
    event = Event(**{f'field_{index}':'value' for index in range(50_000)})
    def forbidden_merge(_):
        raise AssertionError('must not merge fields before admission')
    monkeypatch.setattr(raw, '_model_fields', forbidden_merge)
    try:
        tracemalloc.start()
        assert raw.json_working_size(event, 8192) > 8192
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert peak < 16 * 1024
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()


def test_raw_trace_content_snapshots_containers_and_preserves_wire_values():
    from types import SimpleNamespace
    import json
    from pydantic import BaseModel, field_serializer
    from sagents.v2.runtime.observability.content import trace_content

    class WireModel(BaseModel):
        value: int

        @field_serializer("value")
        def serialize_value(self, value):
            return str(value)

    text = "图像" * 32768
    source = {"messages": [WireModel(value=42), {"media": text}], "extra": ({1: True},)}
    snapshot = trace_content(SimpleNamespace(content_mode="raw"), source)
    expected = json.loads(json.dumps(source, default=lambda obj: obj.model_dump(mode="json")))
    source["messages"][1]["media"] = ""
    assert snapshot == expected
    assert snapshot["messages"][1]["media"] is text


@pytest.mark.parametrize("large_input", [True, False])
def test_oversized_model_trace_retains_reply_diagnostics_and_input_when_possible(
    large_input,
):
    from uuid import uuid4
    from sagents.v2.runtime.observability.contracts import TraceSpan

    exporter = InMemorySpanExporter()
    trace = PhoenixTraceSink(
        endpoint="http://unused/v1/traces",
        exporter=exporter,
        content_mode="raw",
        max_retained_bytes=65536,
    )
    huge = "大" * 100000
    span = TraceSpan(
        trace_id=uuid4().hex,
        span_id=uuid4().hex[:16],
        name="model.request",
        attributes={"input": huge if large_input else {"messages": ["short"]}},
    )
    try:
        trace.start_span(span)
        span.attributes.update(
            {
                "output": huge,
                "first_text_ms": 1234,
                "ttfb_ms": 71,
                "sage.fibre.first_reply.assembled": True,
                "sage.fibre.first_reply.wire": False,
            }
        )
        trace.end_span(span)
        (exported,) = exporter.get_finished_spans()
        attrs = exported.attributes
        assert attrs["sage.content.incomplete"] is True
        assert attrs["sage.content.incomplete_reason"] == "completion_byte_limit"
        assert attrs["sage.fibre.first_reply.assembled"] is True
        assert attrs["sage.fibre.first_reply.wire"] is False
        assert attrs["first_text_ms"] == 1234 and attrs["ttfb_ms"] == 71
        assert "output.value" not in attrs
        if large_input:
            assert "input.value" not in attrs
        else:
            assert json.loads(attrs["input.value"]) == {"messages": ["short"]}
        assert trace.statistics()["retained_bytes"] == 0
    finally:
        trace.close()
