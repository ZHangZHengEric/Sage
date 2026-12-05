from __future__ import annotations

import argparse
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.v2.server.routers import register_routers
from app.v2.server.routers.web import mount_web
from app.v2.server.bootstrap import ServerHost
from app.v2.server.routers.exceptions import register_exception_handlers
from app.v2.server.observability import (
    LoggingSettings,
    MetricsRegistry,
    RequestIdMiddleware,
    build_observability_router,
    init_logging,
)
from app.v2.server.config.settings import ServerSettings
from app.v2.server.shutdown import HTTP_DRAIN_SECONDS, SageServer, shutdown_phase


def create_app(service: ServerHost) -> FastAPI:
    settings = service.settings
    database = service.database
    if service.log_sink is None:
        service.log_sink = init_logging(
            LoggingSettings(
                level=settings.log_level,
                format=settings.log_format,
                directory=settings.log_directory,
            ),
            service_name="sage-server",
        )
    metrics = MetricsRegistry("sage-server")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await database.start()
        try:
            await service.start()
            yield
        finally:
            try:
                await service.close()
            finally:
                with shutdown_phase("database"):
                    await database.stop()

    app = FastAPI(
        title="Sage Server v2",
        version="2.2.0",
        lifespan=lifespan,
        description="Multi-user AG-UI host for sagents.v2.",
    )
    app.state.service = service
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    app.include_router(build_observability_router(service=service, metrics=metrics))
    register_routers(app, jaeger=(settings.effective_trace_backend == "otlp" and bool(settings.jaeger_url)))
    mount_web(app, Path(__file__).parent / "web" / "dist")
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sage Server v2")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data-root", type=Path, default=None)
    args = parser.parse_args(argv)

    load_dotenv(Path(__file__).with_name(".env"), override=False)
    settings = ServerSettings.from_env(data_root=args.data_root)
    settings = replace(
        settings,
        host=args.host or settings.host,
        port=args.port or settings.port,
    )
    from app.v2.server.database import Database, DatabaseSettings

    database = Database(DatabaseSettings(url=settings.database_url()))
    service = ServerHost(settings, database=database)
    config = uvicorn.Config(
        create_app(service),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        log_config=None,
        timeout_graceful_shutdown=HTTP_DRAIN_SECONDS,
    )
    if config.workers != 1:
        parser.error("Sage Server expects a single worker per process")
    server = SageServer(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0 if server.started else 3  # Uvicorn startup failure


if __name__ == "__main__":
    sys.exit(main())
