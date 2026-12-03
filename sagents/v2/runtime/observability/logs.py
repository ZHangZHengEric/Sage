"""Structured operational logging facade. Sink implementations live in plugins/."""

from __future__ import annotations

import logging
import os
import traceback
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.runtime.observability.contracts import (
    LogError,
    LogLevel,
    LogRecord,
    LogSink,
)
from sagents.v2.runtime.observability.log_format import (
    encode_log_record as encode_log_record,
    format_log_record as format_log_record,
    record_reaches_min_level as record_reaches_min_level,
    redact_log_value as redact_log_value,
)


_LOG_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "sage_v2_structured_log_context",
    default=None,
)


@contextmanager
def structured_log_context(**context: Any) -> Iterator[None]:
    """Bind correlation fields across async Runtime and Agent boundaries."""

    current = _LOG_CONTEXT.get() or {}
    token = _LOG_CONTEXT.set({**current, **context})
    try:
        yield
    finally:
        _LOG_CONTEXT.reset(token)


class StructuredLogger:
    """Small context-binding facade that keeps records uniform across layers."""

    def __init__(
        self,
        sink: LogSink,
        component: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        self.sink = sink
        self.component = component
        self.context = dict(context or {})

    def bind(self, **context: Any) -> "StructuredLogger":
        return StructuredLogger(
            self.sink,
            self.component,
            context={**self.context, **context},
        )

    def log(
        self,
        level: LogLevel | str,
        event: str,
        message: str,
        *,
        error: BaseException | None = None,
        attributes: Mapping[str, Any] | None = None,
        diagnostic_attributes: Mapping[str, Any] | None = None,
        **context: Any,
    ) -> None:
        values = {**(_LOG_CONTEXT.get() or {}), **self.context, **context}
        known = {
            key: values.pop(key, None)
            for key in (
                "session_id",
                "run_id",
                "turn_id",
                "step_id",
                "tool_call_id",
                "request_id",
                "correlation_id",
            )
        }
        try:
            record = LogRecord(
                level=LogLevel(level),
                event=event,
                message=message,
                component=self.component,
                process_id=os.getpid(),
                error=_log_error(error, raw=getattr(self.sink, "raw_capture", False)),
                attributes={**values, **dict(attributes or {})},
                **known,
            )
            write_diagnostic = getattr(self.sink, "write_with_diagnostics", None) if diagnostic_attributes else None
            if callable(write_diagnostic):
                write_diagnostic(record, diagnostic_attributes)
            else:
                self.sink.write(record)
        except Exception:
            # Observability is a projection and must never break the operation
            # it is observing.
            return

    def debug(self, event: str, message: str, **kwargs: Any) -> None:
        self.log(LogLevel.DEBUG, event, message, **kwargs)

    def info(self, event: str, message: str, **kwargs: Any) -> None:
        self.log(LogLevel.INFO, event, message, **kwargs)

    def warning(self, event: str, message: str, **kwargs: Any) -> None:
        self.log(LogLevel.WARNING, event, message, **kwargs)

    def error(self, event: str, message: str, **kwargs: Any) -> None:
        self.log(LogLevel.ERROR, event, message, **kwargs)

    def exception(
        self, event: str, message: str, error: BaseException, **kwargs: Any
    ) -> None:
        self.log(LogLevel.ERROR, event, message, error=error, **kwargs)


_ROUTINE_TIMINGS = frozenset(
    {
        "agent.state.commit",
        "session.redis.commit",
        "session.redis.guard_released",
        "agent.preparation.completed",
        "server.admission.phase",
        "session.mysql.archived",
        "session.postgres.archived",
    }
)
_SLOW_OPERATION_MS = 100


class ObservationLogs:
    """Capture evidence independently of output severity, then fan out safely."""

    format_version = "sage.log/v1"

    def __init__(self, outputs, evidence):
        self.outputs, self.evidence = tuple(outputs), evidence
        self.failures = 0
        self.closed = False

    @property
    def path(self):
        return next(
            (output.path for output in self.outputs if hasattr(output, "path")), ""
        )

    @property
    def raw_capture(self):
        return getattr(self.evidence, "raw_capture", False)

    def write(self, record: LogRecord):
        self.write_with_diagnostics(record)

    def write_with_diagnostics(self, record: LogRecord, attributes: Mapping[str, Any] | None = None):
        if self.closed:
            return
        routine = (
            record.level == LogLevel.DEBUG
            and record.event in _ROUTINE_TIMINGS
            and record.error is None
            and record.attributes.get("outcome", "completed") == "completed"
            and isinstance(record.attributes.get("duration_ms"), (int, float))
            and 0 <= record.attributes["duration_ms"] < _SLOW_OPERATION_MS
        )
        if self.raw_capture or not routine:
            writer = getattr(self.evidence, "write", None)
            if writer:
                try:
                    evidence = (
                        record.model_copy(update={"attributes": {**record.attributes, **attributes}})
                        if attributes and getattr(self.evidence, "available", True)
                        else record
                    )
                    writer(evidence)
                except Exception:
                    self.failures += 1
        if routine:
            return
        for output in self.outputs:
            try:
                output.write(record)
            except Exception:
                self.failures += 1

    def close(self):
        if self.closed:
            return
        self.closed = True
        errors = []
        for output in self.outputs:
            try:
                output.close()
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise BaseExceptionGroup("log output shutdown failed", errors)


class _ProcessLogSink:
    """Resolve module-level runtime loggers to the host's current sink."""

    format_version = "sage.log/v1"

    def __init__(self) -> None:
        self.target: LogSink | None = None

    @property
    def raw_capture(self) -> bool:
        return getattr(self.target, "raw_capture", False)

    def write(self, record: LogRecord) -> None:
        if self.target is None:
            from sagents.v2.runtime.observability.plugins.logging_stdout import (
                StdoutLogSink,
            )

            self.target = StdoutLogSink()
        self.target.write(record)

    def close(self) -> None:
        return None


_PROCESS_LOG_SINK = _ProcessLogSink()


def get_logger(component: str) -> StructuredLogger:
    return StructuredLogger(_PROCESS_LOG_SINK, component)


def set_process_log_sink(sink: LogSink) -> None:
    _PROCESS_LOG_SINK.target = sink


def _log_error(error: BaseException | None, *, raw: bool = False) -> LogError | None:
    if error is None:
        return None
    stack = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    if not raw:
        stack = stack[-16_000:]
    if isinstance(error, SageV2Error):
        return LogError(
            type=type(error).__name__,
            message=error.info.message,
            code=error.info.code,
            category=error.info.category.value,
            stack_trace=stack,
        )
    return LogError(
        type=type(error).__name__,
        message=str(error),
        stack_trace=stack,
    )


class StructuredLoggingHandler(logging.Handler):
    def __init__(self, logger: StructuredLogger) -> None:
        super().__init__()
        self.structured_logger = logger

    def emit(self, record: logging.LogRecord) -> None:
        level = (
            LogLevel.CRITICAL
            if record.levelno >= logging.CRITICAL
            else LogLevel.ERROR
            if record.levelno >= logging.ERROR
            else LogLevel.WARNING
            if record.levelno >= logging.WARNING
            else LogLevel.INFO
            if record.levelno >= logging.INFO
            else LogLevel.DEBUG
        )
        error = record.exc_info[1] if record.exc_info else None
        self.structured_logger.log(
            level,
            "python.log",
            record.getMessage(),
            error=error,
            attributes={
                "python_logger": record.name,
                "module": record.module,
                "function": record.funcName,
                "line": record.lineno,
            },
        )


def install_standard_logging(sink: LogSink, *, level: int = logging.INFO) -> None:
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, StructuredLoggingHandler):
            handler.structured_logger = StructuredLogger(sink, "python")
            return
    handler = StructuredLoggingHandler(StructuredLogger(sink, "python"))
    handler.setLevel(level)
    root.addHandler(handler)
    if root.level > level:
        root.setLevel(level)
