from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse, PlainTextResponse

from app.v2.server.observability.metrics import MetricsRegistry


def build_observability_router(
    *,
    service,
    metrics: MetricsRegistry,
) -> APIRouter:
    router = APIRouter()

    def scheduler_health() -> dict[str, str | int | float]:
        try:
            dispatcher = service.application.service("execution.dispatcher")
        except (KeyError, RuntimeError):
            return {"state": "unavailable"}
        health = getattr(dispatcher, "scheduler_health", None)
        if health is None:
            return {"state": "ready" if dispatcher.ready else "stopped"}
        return health()

    @router.get("/livez", include_in_schema=False)
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/readyz", include_in_schema=False)
    async def ready() -> JSONResponse:
        ready = await service.ready()
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ok" if ready else "not_ready", "scheduler": scheduler_health()},
        )

    @router.get("/metrics", include_in_schema=False)
    async def metric_snapshot() -> PlainTextResponse:
        try:
            sink = service.application.service("observability.provider").traces
        except (KeyError, RuntimeError):
            sink = None
        health = scheduler_health()
        for state in ("ready", "retrying", "failed", "stopped", "closed", "unavailable"):
            metrics.set_gauge("scheduler_state", int(health["state"] == state), {"state": state})
        for key, value in health.items():
            if isinstance(value, (int, float)):
                metrics.set_gauge(f"scheduler_{key}", value)
        statistics = getattr(sink, "statistics", None)
        if statistics is not None:
            for name, value in statistics().items():
                metrics.set_gauge(f"trace_{name}", value)
        return PlainTextResponse(
            metrics.render_prometheus(),
            media_type="text/plain; version=0.0.4",
        )

    return router
