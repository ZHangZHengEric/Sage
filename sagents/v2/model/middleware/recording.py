"""SAgents V2 module for model/middleware/recording.py."""

from __future__ import annotations

from dataclasses import replace
from inspect import Parameter, signature

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, cast

from sagents.v2.contracts.common import utc_now
from sagents.v2.model.contracts import (
    ModelCapabilities,
    ModelEventKind,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
)
from sagents.v2.model.provider import ModelProvider
from sagents.v2.prompt_i18n import prompt_text
from sagents.v2.model.wire_diagnostics import WireCapture, wire_capture, wire_request_observer
from sagents.v2.runtime.observability.content import trace_content
from sagents.v2.runtime.observability.contracts import (
    DiagnosticSink,
    LogSink,
    TraceKind,
    TraceSink,
    TraceStatus,
)
from sagents.v2.runtime.observability.logs import StructuredLogger
from sagents.v2.runtime.observability.performance.recording import ModelTiming, PerformanceRecorder
from sagents.v2.runtime.observability.timing import elapsed_ms, measure_framework_phase
from sagents.v2.runtime.observability.traces import (
    SpanHandle,
    StructuredTracer,
    current_trace_context,
    new_trace_id,
)


_run_session: ContextVar[tuple[str, str] | None] = ContextVar("model_trace_run_session", default=None)


def _fibre_instructions(request: ModelRequest) -> tuple[str, ...]:
    # Tool selection may hide spawn on a particular step, so also check
    # the roster segment in the assembled system messages.
    if not any(tool.name == "sys_spawn_agent" for tool in request.tools) and not any(
        message.role == "system"
        and isinstance(
            ids := message.metadata.get("context_segment_ids"), (tuple, list)
        )
        and "agent_roster" in ids
        for message in request.messages
    ):
        return ()
    return tuple(
        block.text
        for message in request.messages
        if message.role in ("system", "developer")
        for block in message.content
        if block.kind == "text" and block.text
    )


def _wire_instruction_texts(payload):
    """Check only instruction fields, never echoed user text or tool results."""

    def parts(content):
        if isinstance(content, str):
            yield content
        elif isinstance(content, (list, tuple)):
            for part in content:
                if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                    yield part["text"]

    for key in ("instructions", "system", "systemInstruction", "system_instruction"):
        value = payload.get(key)
        yield from parts(value.get("parts") if isinstance(value, Mapping) else value)
    for key in ("messages", "input"):
        messages = payload.get(key)
        if isinstance(messages, (list, tuple)):
            for message in messages:
                if isinstance(message, Mapping) and message.get("role") in (
                    "system",
                    "developer",
                ):
                    yield from parts(message.get("content"))


def _model_span_content(sink: TraceSink | None, value: Any) -> Any:
    # StructuredTracer and SpanHandle synchronously snapshot raw attributes.
    # Redacted and metadata-only sinks still apply their collection policy here.
    if getattr(sink, "content_mode", None) == "raw":
        return value
    return trace_content(sink, value)


@contextmanager
def bind_model_trace_session(run_id: str, session_id: str):
    """Reuse the session identity from an already loaded Run snapshot."""
    token = _run_session.set((run_id, session_id))
    try:
        yield
    finally:
        _run_session.reset(token)


class RecordingModelProvider:
    """ModelProvider decorator that records every attempted model request."""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        sink: DiagnosticSink | Callable[[], DiagnosticSink],
        session_id_resolver: Callable[[str], Awaitable[str]],
        provider_metadata: Mapping[str, Any] | None = None,
        trace_sink: TraceSink | None = None,
        log_sink: LogSink | None = None,
        performance: PerformanceRecorder | None = None,
    ) -> None:
        self.provider = provider
        self._sink = sink
        self.performance = performance
        self._diagnostic_timestamps: dict[str, tuple[bool, bool]] = {}
        self.session_id_resolver = session_id_resolver
        self.provider_metadata = dict(provider_metadata or {})
        self.trace_sink = trace_sink
        self.tracer = StructuredTracer(self.trace_sink, "model")
        self.logger = (
            StructuredLogger(log_sink, "sagents.model")
            if log_sink is not None
            else None
        )

    @property
    def sink(self) -> DiagnosticSink:
        if callable(self._sink) and not callable(getattr(self._sink, "begin_model_request", None)):
            return self._sink()
        return cast(DiagnosticSink, self._sink)

    def _log(
        self,
        event: str,
        message: str,
        *,
        session_id: str,
        request: ModelRequest,
        error: BaseException | None = None,
        attributes: Mapping[str, Any] | None = None,
        level: str = "info",
    ) -> None:
        if self.logger is None:
            return
        bound = self.logger.bind(
            session_id=session_id,
            run_id=request.run_id,
            request_id=request.request_id,
        )
        if error is not None:
            bound.exception(event, message, error, attributes=attributes)
            return
        bound.log(level, event, message, attributes=attributes)

    async def _diagnose(self, method: str, **kwargs: Any) -> None:
        try:
            sink = self.sink
            callback = getattr(sink, method)
            if "observed_at" in kwargs and method != "record_model_first_token":
                legacy_token_callback = getattr(sink, "record_model_first_token", None)
                if method not in self._diagnostic_timestamps:
                    parameters = signature(callback).parameters
                    accepts_kwargs = any(
                        parameter.kind == Parameter.VAR_KEYWORD for parameter in parameters.values()
                    )
                    self._diagnostic_timestamps[method] = (
                        "observed_at" in parameters or accepts_kwargs,
                        "first_token_at" in parameters or (accepts_kwargs and not callable(legacy_token_callback)),
                    )
                accepts_observed_at, accepts_first_token_at = self._diagnostic_timestamps[method]
                if not accepts_observed_at:
                    kwargs.pop("observed_at")
                if not accepts_first_token_at:
                    first_token_at = kwargs.pop("first_token_at", None)
                    if first_token_at is not None and callable(legacy_token_callback):
                        # SDK sinks using the earlier callback still receive their timing.
                        await self._diagnose(
                            "record_model_first_token", session_id=kwargs["session_id"],
                            request=kwargs["request"], observed_at=first_token_at,
                        )
            await callback(**kwargs)
        except Exception:
            if self.logger is not None:
                self.logger.warning(
                    "model.diagnostics.failed",
                    "model diagnostic write failed",
                    attributes={"operation": method},
                )

    async def capabilities(self, model_binding: str) -> ModelCapabilities:
        return await self.provider.capabilities(model_binding)

    async def probe_capabilities(self, request):
        return await self.provider.probe_capabilities(request)

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        return self._stream(request)

    async def _stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        scope = _run_session.get()
        if scope is not None and scope[0] == request.run_id:
            session_id = scope[1]
        else:
            with measure_framework_phase("model_trace_session_lookup"):
                session_id = await self.session_id_resolver(request.run_id)
        started_at = utc_now()
        purpose = (
            request.metadata.get("purpose")
            or self.provider_metadata.get("purpose")
            or "agent"
        )
        timing = None
        if self.performance is not None and self.performance.enabled:
            timing = ModelTiming(
                session_id, request.run_id, request.request_id, purpose,
                request.metadata.get("turn_id"), started_at,
            )
            self.performance.record_model(timing)

        def finish_timing(ended_at):
            if timing is not None and self.performance is not None:
                self.performance.record_model(replace(
                    timing, ended_at=ended_at, first_token_at=first_token_at, first_text_at=first_text_at,
                ))

        self._log(
            "model.request.started",
            "model request started",
            session_id=session_id,
            request=request,
            attributes={
                "model_binding": request.model_binding,
                "purpose": purpose,
                "agent_id": self.provider_metadata.get("agent_id"),
            },
        )
        active = current_trace_context()
        span = self.tracer.start_span(
            "model.request",
            kind=TraceKind.CLIENT,
            session_id=session_id,
            run_id=request.run_id,
            request_id=request.request_id,
            trace_id=active[0] if active else new_trace_id(),
            attributes={
                "model_binding": request.model_binding,
                "purpose": purpose,
                "input": _model_span_content(
                    self.trace_sink,
                    {"messages": request.messages, "tools": request.tools},
                ),
                "model_parameters": {
                    key: value
                    for key, value in {
                        "temperature": request.temperature,
                        "max_output_tokens": request.max_output_tokens,
                        "tool_choice": request.tool_choice,
                        "response_format": request.response_format,
                    }.items()
                    if value is not None
                },
            },
        )
        instructions = (
            _fibre_instructions(request) if self.trace_sink is not None else ()
        )
        policy = None
        if instructions:
            policy = next(
                (
                    rule
                    for rule in (
                        prompt_text("fibre_routing", "zh").split("{opening}")[0],
                        prompt_text("fibre_routing", "en").split("{opening}")[0],
                        prompt_text("fibre_first_reply", "zh"),
                        prompt_text("fibre_first_reply", "en"),
                    )
                    if any(rule in text for text in instructions)
                ),
                None,
            )
        if policy or any(tool.name == "sys_spawn_agent" for tool in request.tools):
            span.span.attributes["sage.fibre.first_reply.assembled"] = bool(policy)
        began = False
        latest_attempt = None

        async def begin():
            nonlocal began, latest_attempt
            if began:
                return
            began = True
            metadata = self.provider_metadata
            wire_request = None
            if latest_attempt is not None:
                wire_request, model, provider_id = latest_attempt
                latest_attempt = None
                metadata = {**metadata, "provider_id": provider_id}
                if "model" not in wire_request:
                    metadata["model"] = model
            await self._diagnose(
                "begin_model_request",
                session_id=session_id,
                request=request,
                provider=metadata,
                wire_request=wire_request,
                observed_at=started_at,
            )

        async def observe_request(payload, *, model, provider, parameters):
            nonlocal latest_attempt
            # Save one body when the stream starts or the attempts terminate.
            # Compatibility negotiation can replace the body before either.
            span.span.attributes.update(
                model=model, request_model=model, provider=provider, model_parameters=parameters,
            )
            if policy:
                wire = tuple(_wire_instruction_texts(payload))
                span.span.attributes["sage.fibre.first_reply.wire"] = any(
                    policy in text for text in wire
                )
                span.span.attributes["sage.fibre.missing_instruction_blocks"] = sum(
                    not any(block in text for text in wire) for block in instructions
                )
            if not began:
                latest_attempt = payload, model, provider

        finalized = False
        first_token_at = None
        first_text_at = None
        first_output_traced = False

        def trace_first_output() -> None:
            nonlocal first_output_traced
            if first_output_traced:
                return
            if first_token_at is not None:
                span.add_event("first_token", timestamp=first_token_at)
            if first_text_at is not None:
                span.add_event("first_text", timestamp=first_text_at)
                span.span.attributes["first_text_ms"] = elapsed_ms(
                    started_at, first_text_at
                )
            first_output_traced = True

        provider_stream = None
        capture = None
        normalized_capture = None
        if (callable(getattr(self.sink, "record_model_stream", None))
                and getattr(self.sink, "raw_capture", True)):
            limit = 8 * 1024 * 1024
            capture = WireCapture(max_bytes=limit)
            normalized_capture = WireCapture(max_bytes=limit)
        try:
            provider_stream = self.provider.stream(request)
            async for event in _observed_events(provider_stream, capture, observe_request):
                completed = event.kind == ModelEventKind.COMPLETED
                first_token = (
                    first_token_at is None
                    and event.kind in {ModelEventKind.TEXT_DELTA, ModelEventKind.REASONING_DELTA}
                    and event.delta
                )
                first_text = first_text_at is None and (
                    (event.kind == ModelEventKind.TEXT_DELTA and event.delta and event.delta.strip())
                    or (completed and event.response and event.response.text.strip())
                )
                observed_at = utc_now() if completed or first_token or first_text else None
                if not began:
                    await begin()
                # Keep partial output even if normalization later rejects Tool JSON.
                if normalized_capture is not None and not completed:
                    normalized_capture.append(event, snapshot=False)
                if first_token:
                    # Defer persistence so it never delays delivery of the first token.
                    first_token_at = observed_at
                if first_text:
                    assert observed_at is not None
                    first_text_at = observed_at
                    if timing is None:
                        self._log(
                            "model.first_text", "收到模型首段正文", level="debug",
                            session_id=session_id, request=request,
                            attributes={"model_binding": request.model_binding, "purpose": purpose,
                                        "first_text_at": first_text_at.isoformat(),
                                        "first_text_ms": elapsed_ms(started_at, first_text_at)},
                        )
                if completed:
                    with measure_framework_phase("model_observation_finalize"):
                        assert event.response is not None and observed_at is not None
                        trace_first_output()
                        await self._diagnose(
                            "complete_model_request",
                            session_id=session_id,
                            request=request,
                            response=event.response,
                            observed_at=observed_at,
                            first_token_at=first_token_at,
                        )
                        with measure_framework_phase("model_trace_completion_wall"):
                            _end_model_span(
                                span, started_at, first_token_at, finished=observed_at, response=event.response
                            )
                        self._log(
                            "model.request.completed",
                            "model request completed",
                            session_id=session_id,
                            request=request,
                            attributes={
                                "model_binding": request.model_binding,
                                "purpose": purpose,
                                "agent_id": self.provider_metadata.get("agent_id"),
                                "finish_reason": event.response.finish_reason,
                                "duration_ms": elapsed_ms(started_at, observed_at),
                                "ttfb_ms": elapsed_ms(started_at, first_token_at),
                                "first_text_at": first_text_at.isoformat() if first_text_at is not None else None,
                                "first_text_ms": elapsed_ms(started_at, first_text_at),
                            },
                        )
                        finish_timing(observed_at)
                        finalized = True
                yield event
        except BaseException as exc:
            # A consumer may close immediately after COMPLETED (summaries do
            # this). GeneratorExit/cancellation must not overwrite the already
            # authoritative successful diagnostic and span.
            if finalized:
                raise
            observed_at = utc_now()
            await begin()
            trace_first_output()
            await self._diagnose(
                "fail_model_request",
                session_id=session_id,
                request=request,
                error=exc,
                observed_at=observed_at,
                first_token_at=first_token_at,
            )
            _end_model_span(span, started_at, first_token_at, finished=observed_at, error=exc)
            self._log(
                "model.request.failed",
                "model request failed",
                session_id=session_id,
                request=request,
                error=exc,
                attributes={"model_binding": request.model_binding, "purpose": purpose},
            )
            finish_timing(observed_at)
            finalized = True
            raise
        finally:
            if capture is not None and normalized_capture is not None:
                await self._diagnose(
                    "record_model_stream", session_id=session_id, request=request,
                    evidence={
                              "wire_events": capture.events, "wire_event_count": capture.observed,
                              "dropped_wire_events": capture.dropped,
                              "wire_capture_available": bool(capture.observed),
                              "normalized_events": normalized_capture.events,
                              "dropped_normalized_events": normalized_capture.dropped},
                )
            try:
                closer = getattr(provider_stream, "aclose", None)
                if closer is not None:
                    await closer()
            finally:
                if not finalized:
                    closed = RuntimeError("model stream closed before completion")
                    observed_at = utc_now()
                    try:
                        await begin()
                        trace_first_output()
                        await self._diagnose(
                            "fail_model_request",
                            session_id=session_id,
                            request=request,
                            error=closed,
                            observed_at=observed_at,
                            first_token_at=first_token_at,
                        )
                        self._log(
                            "model.request.failed",
                            "model request failed",
                            session_id=session_id,
                            request=request,
                            error=closed,
                            attributes={
                                "model_binding": request.model_binding,
                                "purpose": purpose,
                            },
                        )
                    finally:
                        finish_timing(observed_at)
                        _end_model_span(span, started_at, first_token_at, finished=observed_at, error=closed)


def _end_model_span(
    span: SpanHandle,
    started_at: datetime,
    first_token_at: datetime | None,
    *,
    finished: datetime,
    error: BaseException | None = None,
    response: ModelResponse | None = None,
) -> None:
    attributes: dict[str, Any] = {
        "duration_ms": elapsed_ms(started_at, finished),
        "ttfb_ms": elapsed_ms(started_at, first_token_at),
    }
    if first_token_at is not None:
        attributes["completion_start_time"] = first_token_at.isoformat()
    if response is not None:
        attributes.update(
            {
                "output": _model_span_content(
                    span.sink,
                    {"text": response.text, "tool_calls": response.tool_calls},
                ),
                "finish_reason": response.finish_reason,
                "model": response.provider_metadata.get("model")
                or next(iter(response.usage.models), None)
                or span.span.attributes.get("model"),
                "provider": response.provider_metadata.get("provider_id"),
            }
        )
        usage = response.usage
        if usage.reported or usage.input_tokens or usage.output_tokens:
            attributes["usage"] = {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cached_input_tokens": usage.cached_input_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
            }
        if usage.cost is not None:
            attributes["cost"] = usage.cost
    span.end(
        TraceStatus.ERROR if error is not None else TraceStatus.OK,
        error=error,
        attributes={
            key: value for key, value in attributes.items() if value is not None
        },
    )


async def _observed_events(stream, capture, observe_request):
    iterator = stream.__aiter__()
    while True:
        wire_token = wire_capture.set(capture)
        request_token = wire_request_observer.set(observe_request)
        try:
            event = await anext(iterator)
        except StopAsyncIteration:
            return
        finally:
            # An iterator can be resumed by a different task after a yield.
            wire_request_observer.reset(request_token)
            wire_capture.reset(wire_token)
        yield event
