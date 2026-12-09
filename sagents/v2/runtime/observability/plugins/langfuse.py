"""Langfuse projection over the shared OTLP transport."""

from __future__ import annotations

import base64
import importlib.util
import json
from typing import Any
from urllib.parse import urlsplit

from sagents.v2.runtime.observability.contracts import TraceSpan, TraceStatus
from sagents.v2.runtime.observability.plugins._shared.otlp_transport import (
    OtlpTraceTransport,
)


_METADATA = "langfuse.observation.metadata."
_SCOPE_FIELDS = (
    "session_id", "run_id", "turn_id", "step_id", "request_id",
    "correlation_id", "tool_call_id",
)
_OBSERVATION_FIELDS = (
    "agent_id", "tenant_id", "purpose", "run_state", "resumed",
    "ttfb_ms", "first_text_ms",
)


def _move_metadata(values, keys):
    for key in keys:
        if key in values:
            values[_METADATA + key] = values.pop(key)


def langfuse_available() -> bool:
    try:
        return (
            importlib.util.find_spec("opentelemetry.sdk.trace") is not None
            and importlib.util.find_spec(
                "opentelemetry.exporter.otlp.proto.http.trace_exporter"
            )
            is not None
        )
    except ModuleNotFoundError:
        return False


class LangfuseTraceSink(OtlpTraceTransport):
    plugin_id = "sage.trace.langfuse"
    name = "Langfuse trace sink"
    description = "Exports Agent, model and tool observations to Langfuse."

    def __init__(
        self,
        *,
        base_url: str,
        public_key: str,
        secret_key: str,
        ingestion_version: int = 4,
        **options: Any,
    ) -> None:
        self.validate_configuration(base_url, public_key, secret_key, ingestion_version)
        authorization = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        headers = {"Authorization": f"Basic {authorization}"}
        if ingestion_version == 4:
            headers["x-langfuse-ingestion-version"] = "4"
        super().__init__(
            endpoint=f"{base_url.rstrip('/')}/api/public/otel/v1/traces",
            protocol="http",
            headers=headers,
            **options,
        )

    @staticmethod
    def validate_configuration(base_url: str, public_key: str, secret_key: str,
                               ingestion_version: int = 4) -> None:
        url = urlsplit(base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.netloc
            or url.username
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "Langfuse base_url must be an HTTP(S) URL without credentials, query or fragment"
            )
        if not public_key or not secret_key:
            raise ValueError(
                "Langfuse public and secret key environment variables must be set"
            )
        if ingestion_version not in {3, 4}:
            raise ValueError("Langfuse ingestion_version must be 3 or 4")

    def _identity(self, span):
        values = super()._identity(span)
        _move_metadata(values, _SCOPE_FIELDS)
        return values

    def _project(self, span: TraceSpan, values: dict[str, Any], body: dict[str, Any]):
        values.update(
            {
                "langfuse.observation.type": {
                    "agent.run": "agent",
                    "model.request": "generation",
                    "tool.call": "tool",
                }.get(span.name, "span"),
                "langfuse.session.id": values.pop("root_session_id", None) or span.session_id,
                "langfuse.user.id": values.pop("user_id", None),
                "langfuse.environment": self.environment,
                "langfuse.observation.input": body["input"],
                "langfuse.observation.output": body["output"],
                "langfuse.observation.level": "ERROR"
                if span.status is TraceStatus.ERROR
                else "WARNING"
                if values.get("run_state") == "cancelled"
                else "DEFAULT",
                "langfuse.observation.status_message": values.pop("status_message", None),
            }
        )
        _move_metadata(values, _SCOPE_FIELDS + _OBSERVATION_FIELDS)
        _move_metadata(values, [key for key in values if key.startswith("sage.performance.")])
        if span.error:
            from sagents.v2.runtime.observability.content import safe_trace_value

            values["langfuse.observation.status_message"] = safe_trace_value(
                span.error.message
            )
        if span.name == "model.request":
            values.update(
                {
                    "langfuse.observation.model.name": values.pop("model", None),
                    "langfuse.observation.model.parameters": values.pop("model_parameters", None),
                    "langfuse.observation.completion_start_time": values.pop("completion_start_time", None),
                }
            )
            usage = values.pop("usage", None)
            if usage is not None:
                # Cache/reasoning are subsets in Sage. Export disjoint types so
                # Langfuse totals and per-type prices do not double count them.
                cached = min(usage["input_tokens"], usage.get("cached_input_tokens", 0))
                reasoning = min(
                    usage["output_tokens"], usage.get("reasoning_tokens", 0)
                )
                values["langfuse.observation.usage_details"] = json.dumps(
                    {
                        "input": usage["input_tokens"] - cached,
                        "input_cached_tokens": cached,
                        "output": usage["output_tokens"] - reasoning,
                        "output_reasoning_tokens": reasoning,
                    }
                )
            cost = values.pop("cost", None)
            if cost is not None:
                values["langfuse.observation.cost_details"] = json.dumps(
                    {"total": cost}
                )
