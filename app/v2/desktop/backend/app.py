from __future__ import annotations

from app.v2.desktop.backend.rsi import RsiStart, RsiApply, RsiResumeOptions
from app.v2.desktop.backend.rsi_save import RsiSaveAs, save_rsi_version_as_agent
from sagents.v2.optimization.dataset import validate_imported_dataset
from sagents.v2.optimization.dataset_versions import DatasetRevisionRequest
from app.v2.desktop.backend.rsi_evaluation import EvaluationPlan, ScorerImport
from app.v2.desktop.backend.rsi_user_simulator import UserSimulatorImport

import asyncio
import base64
import binascii
from collections.abc import Callable
from contextlib import asynccontextmanager
import json
import secrets
import time
from typing import Any, Literal
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.responses import Response as RawResponse
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sagents.v2.contracts.session_commit import SessionMergeStrategy
from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.contracts.common import new_id
from sagents.v2.agent.multi_agent.background import BackgroundTaskInstruction, BackgroundTaskReply, BackgroundTaskStop, BackgroundTasks

from app.v2.desktop.backend.schemas import (
    AgentCreate,
    AgentSettingsPatch,
    ComponentSelectionRequest,
    DesktopRunRequest,
    DesktopV2Settings,
    MCPConnectionRequest,
    ModelProviderCreate,
    ModelProviderPatch,
    RunMessageContent,
)
from app.v2.desktop.backend.service import DesktopV2Service
from app.v2.desktop.backend.desktop_plugin_api import plugin_router
from app.v2.desktop.backend.studio import StudioSyncRequest
from app.v2.desktop.backend.anytool import DesktopV2AnyToolApp
from app.v2.desktop.backend.runtime_protocol import (
    SIDECAR_PROTOCOL,
    SIDECAR_REVISION,
)
from app.v2.desktop.backend.sidecar_lifecycle import SidecarClientLeases
from app.v2.desktop.backend.terminal import TerminalSessionManager

_MAX_UPLOAD_BYTES = 64 * 1024 * 1024


def get_desktop_user_id(request: Request) -> str:
    return str(request.state.user_claims.get("userid") or "default_user")


class ProjectRequest(BaseModel):
    name: str = ""
    path: str
    source: Literal["user", "rsi"] = "user"


class SkillFolderImportRequest(BaseModel):
    path: str


class SteerRequest(BaseModel):
    turn_id: str
    text: str = ""
    content: list[RunMessageContent] = Field(default_factory=list)


class InteractionReplyRequest(BaseModel):
    interaction_id: str
    decision: str
    payload: dict[str, Any] = Field(default_factory=dict)


class PublishSessionCommitRequest(BaseModel):
    merge_strategy: SessionMergeStrategy = SessionMergeStrategy.REQUIRE_UNCHANGED_BASE


class RejectSessionCommitRequest(BaseModel):
    reason: str = "rejected_by_user"


class TerminalCreateRequest(BaseModel):
    agent_id: str
    workspace_id: str = ""
    columns: int = Field(default=100, ge=10, le=500)
    rows: int = Field(default=30, ge=2, le=500)


class TerminalInputRequest(BaseModel):
    data: str


class TerminalResizeRequest(BaseModel):
    columns: int = Field(ge=10, le=500)
    rows: int = Field(ge=2, le=500)


def _success(data: Any = None) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


async def _safe(call):
    try:
        return await call
    except SageV2Error as exc:
        status = (
            404
            if exc.info.code.endswith("not_found")
            or exc.info.code.endswith("_not_found")
            else 429
            if exc.info.category == ErrorCategory.RATE_LIMITED
            else 409
            if exc.info.category == ErrorCategory.CONFLICT
            else 403
            if exc.info.category
            in {ErrorCategory.AUTHENTICATION, ErrorCategory.AUTHORIZATION}
            else 400
        )
        raise HTTPException(
            status_code=status,
            detail=exc.info.model_dump(mode="json"),
        ) from exc
    except (ValueError, RuntimeError, FileNotFoundError, PermissionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _stream_model_probe(run):
    from sagents.v2.model.capability_probe import model_probe_progress

    async def frames():
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        def progress(stage, completed, total):
            queue.put_nowait({
                "kind": "progress", "stage": stage,
                "completed": completed, "total": total,
            })

        async def execute():
            try:
                progress("connection", 0, 0)
                with model_probe_progress(progress):
                    result = await _safe(run())
                queue.put_nowait({"kind": "result", "data": result})
            except HTTPException as exc:
                queue.put_nowait({
                    "kind": "error", "status": exc.status_code, "detail": exc.detail,
                })
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(execute())
        try:
            while (frame := await queue.get()) is not None:
                yield json.dumps(frame) + "\n"
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(frames(), media_type="application/x-ndjson")


def create_app(
    *,
    service: DesktopV2Service | None = None,
    terminal_manager: TerminalSessionManager | None = None,
    build_id: str = "manual",
    auth_token: str,
    shutdown_requested: Callable[[], None] | None = None,
    client_lease_ttl_seconds: float = 30.0,
) -> FastAPI:
    if not auth_token.strip():
        raise ValueError("Desktop sidecar auth token must not be empty")
    runtime_service = service or DesktopV2Service()
    terminals = terminal_manager or TerminalSessionManager()
    client_leases = SidecarClientLeases(
        ttl_seconds=client_lease_ttl_seconds,
        keep_alive=lambda: (
            runtime_service.has_background_work()
            if hasattr(runtime_service, "has_background_work")
            else getattr(runtime_service, "rsi_active", False)
        ),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        lease_watcher = (
            asyncio.create_task(
                client_leases.watch(shutdown_requested),
                name="desktop-sidecar-client-leases",
            )
            if shutdown_requested is not None
            else None
        )
        try:
            runtime_service.logger.info(
                "application.started",
                "Desktop API application started",
            )
            await runtime_service.initialize_agent_workspace()
            yield
        except Exception as exc:
            runtime_service.logger.exception(
                "application.lifecycle_failed",
                "Desktop API application lifecycle failed",
                exc,
            )
            raise
        finally:
            if lease_watcher is not None:
                lease_watcher.cancel()
                await asyncio.gather(lease_watcher, return_exceptions=True)
            await terminals.close()
            runtime_service.logger.info(
                "application.stopped",
                "Desktop API application stopped",
            )
            close_service = getattr(runtime_service, "close", None)
            if close_service is not None:
                await close_service()
            else:
                close_store = getattr(runtime_service.session_store, "close", None)
                if close_store is not None:
                    await close_store()

    app = FastAPI(
        title="Sage Desktop v2",
        version="2.2.0",
        lifespan=lifespan,
    )
    app.state.v2_service = runtime_service
    app.state.terminal_manager = terminals
    app.state.client_leases = client_leases
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1", "http://localhost"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    desktop_catalog = getattr(runtime_service, "catalog", None)
    if desktop_catalog is not None:
        app.mount(
            "/api/mcp/anytool",
            DesktopV2AnyToolApp(desktop_catalog),
        )

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request_id = request.headers.get("X-Request-Id") or new_id("request")
        request.state.request_id = request_id
        started = time.monotonic()
        supplied_token = request.headers.get("Authorization") or ""
        expected_token = f"Bearer {auth_token}"
        if not secrets.compare_digest(supplied_token, expected_token):
            runtime_service.logger.warning(
                "api.request.unauthenticated",
                "Desktop API request did not present the launch capability",
                request_id=request_id,
                attributes={"method": request.method, "path": request.url.path},
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "invalid Desktop sidecar capability"},
                headers={
                    "WWW-Authenticate": "Bearer",
                    "X-Request-Id": request_id,
                },
            )
        request.state.user_claims = {
            "userid": "default_user",
            "role": "admin",
        }
        request_logger = runtime_service.logger.bind(request_id=request_id)
        quiet = request.url.path in {"/health", "/active"}
        (request_logger.debug if quiet else request_logger.info)(
            "api.request.started",
            "Desktop API request started",
            attributes={"method": request.method, "path": request.url.path},
        )
        try:
            response = await call_next(request)
        except Exception as exc:
            request_logger.exception(
                "api.request.failed",
                "Desktop API request failed",
                exc,
                attributes={
                    "method": request.method,
                    "path": request.url.path,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                },
            )
            raise
        log = (
            request_logger.warning
            if response.status_code >= 400
            else request_logger.debug
            if quiet
            else request_logger.info
        )
        log(
            "api.request.completed",
            "Desktop API request completed",
            attributes={
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
            },
        )
        response.headers["X-Request-Id"] = request_id
        return response

    @app.exception_handler(HTTPException)
    async def log_http_exception(request: Request, exc: HTTPException):
        request_id = getattr(request.state, "request_id", None)
        runtime_service.logger.warning(
            "api.request.rejected",
            "Desktop API request was rejected",
            request_id=request_id,
            attributes={
                "method": request.method,
                "path": request.url.path,
                "status_code": exc.status_code,
                "detail": exc.detail,
            },
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=jsonable_encoder({"detail": exc.detail}),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def log_validation_exception(request: Request, exc: RequestValidationError):
        request_id = getattr(request.state, "request_id", None)
        errors = exc.errors()
        runtime_service.logger.warning(
            "api.request.validation_failed",
            "Desktop API request validation failed",
            request_id=request_id,
            attributes={
                "method": request.method,
                "path": request.url.path,
                "status_code": 422,
                "errors": errors,
            },
        )
        return JSONResponse(
            status_code=422,
            content=jsonable_encoder({"detail": errors}),
        )

    @app.get("/health")
    async def health():
        if client_leases.closing:
            raise HTTPException(status_code=503, detail="Desktop sidecar is shutting down")
        return _success(
            {
                "status": "ok",
                "protocol": SIDECAR_PROTOCOL,
                "revision": SIDECAR_REVISION,
                "build_id": build_id,
            }
        )

    @app.get("/active")
    async def active():
        return _success(
            {
                "status": "ok",
                "protocol": SIDECAR_PROTOCOL,
                "revision": SIDECAR_REVISION,
                "build_id": build_id,
            }
        )

    @app.put("/api/v2/runtime/clients/{client_id}")
    async def attach_runtime_client(client_id: str):
        result = await _safe(client_leases.attach(client_id))
        return _success(
            {
                "active_clients": result.active_clients,
                "lease_ttl_seconds": client_leases.ttl_seconds,
            }
        )

    @app.delete("/api/v2/runtime/clients/{client_id}")
    async def detach_runtime_client(client_id: str):
        result = await _safe(client_leases.detach(client_id))
        if result.shutdown_requested and shutdown_requested is not None:
            asyncio.get_running_loop().call_soon(shutdown_requested)
        return _success(
            {
                "active_clients": result.active_clients,
                "shutdown_requested": result.shutdown_requested,
            }
        )

    @app.post("/api/v2/runtime/shutdown-if-idle")
    async def shutdown_runtime_if_idle():
        result = await _safe(client_leases.request_shutdown_if_idle())
        if result.shutdown_requested and shutdown_requested is not None:
            asyncio.get_running_loop().call_soon(shutdown_requested)
        return _success(
            {
                "active_clients": result.active_clients,
                "shutdown_requested": result.shutdown_requested,
            }
        )

    @app.put("/api/v2/studios/{studio_id}")
    async def sync_studio(studio_id: str, value: StudioSyncRequest, request: Request):
        return _success(
            await _safe(
                runtime_service.sync_studio(
                    studio_id, value, get_desktop_user_id(request)
                )
            )
        )

    @app.get("/api/v2/studios/{studio_id}/members/{member_id}/turns/{turn_id}/run")
    async def studio_run(studio_id: str, member_id: str, turn_id: str, request: Request):
        return _success(await _safe(runtime_service.find_studio_run(
            studio_id, member_id, turn_id, get_desktop_user_id(request),
        )))

    @app.get("/api/v2/studios/{studio_id}/messages")
    async def studio_messages(
        studio_id: str, request: Request, after_sequence: int = 0, limit: int = 100
    ):
        return _success(
            await _safe(
                runtime_service.read_studio(
                    studio_id,
                    get_desktop_user_id(request),
                    after_sequence=after_sequence,
                    limit=limit,
                )
            )
        )

    @app.get("/api/v2/agents")
    async def list_agents(request: Request):
        return _success(
            await _safe(runtime_service.list_agents(get_desktop_user_id(request)))
        )

    @app.post("/api/v2/agents")
    async def create_agent(value: AgentCreate, request: Request):
        return _success(
            await _safe(
                runtime_service.create_agent(value, get_desktop_user_id(request))
            )
        )

    @app.post("/api/v2/agents/{agent_id}/rsi/datasets")
    async def import_rsi_dataset(agent_id: str, value: dict, request: Request):
        async def validate_and_import():
            return await runtime_service.import_rsi_dataset(agent_id, validate_imported_dataset(value), get_desktop_user_id(request))
        return _success(await _safe(validate_and_import()))

    @app.get("/api/v2/agents/{agent_id}/rsi/datasets/{version_id}")
    async def rsi_dataset(agent_id: str, version_id: str, request: Request):
        return _success(await _safe(runtime_service.rsi_dataset(agent_id, version_id, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/datasets/{version_id}/revisions")
    async def revise_rsi_dataset(agent_id: str, version_id: str, value: DatasetRevisionRequest, request: Request):
        return _success(await _safe(runtime_service.revise_rsi_dataset(agent_id, version_id, value, get_desktop_user_id(request))))

    @app.get("/api/v2/agents/{agent_id}/rsi")
    async def rsi_history(agent_id: str, request: Request):
        return _success(await _safe(runtime_service.rsi_history(agent_id, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi")
    async def rsi_start(agent_id: str, value: RsiStart, request: Request):
        return _success(await _safe(runtime_service.start_rsi(agent_id, value, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/user-simulators")
    async def import_rsi_user_simulator(agent_id: str, value: UserSimulatorImport, request: Request):
        return _success(await _safe(runtime_service.import_rsi_user_simulator(agent_id, value, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/scorers")
    async def import_rsi_scorer(agent_id: str, value: ScorerImport, request: Request):
        return _success(await _safe(runtime_service.import_rsi_scorer(agent_id, value, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/evaluation-plans")
    async def import_rsi_evaluation_plan(agent_id: str, value: EvaluationPlan, request: Request):
        return _success(await _safe(runtime_service.import_rsi_evaluation_plan(agent_id, value, get_desktop_user_id(request))))

    @app.get("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/dataset")
    async def rsi_run_dataset(agent_id: str, run_id: str, request: Request):
        return _success(await _safe(runtime_service.rsi_run_dataset(agent_id, run_id, get_desktop_user_id(request))))

    @app.delete("/api/v2/agents/{agent_id}/rsi/runs/{run_id}")
    async def delete_rsi_run(agent_id: str, run_id: str, request: Request):
        return _success(await _safe(runtime_service.delete_rsi_run(agent_id, run_id, get_desktop_user_id(request))))

    @app.get("/api/v2/agents/{agent_id}/rsi/runs/{run_id}")
    async def rsi_run(agent_id: str, run_id: str, request: Request, after_sequence: int = 0, compact: bool = False, overview: bool = False,
                      retry_overview: bool = False):
        return _success(await _safe(runtime_service.rsi_run(agent_id, run_id, get_desktop_user_id(request),
            after_sequence=after_sequence, compact=compact, overview=overview, retry_overview=retry_overview)))

    @app.get("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/events")
    async def rsi_event_metadata(agent_id: str, run_id: str, request: Request, after_sequence: int = 0):
        return _success(await _safe(runtime_service.rsi_event_metadata(
            agent_id, run_id, get_desktop_user_id(request), after_sequence)))

    @app.get("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/result/cases/{part}")
    async def rsi_result_case(agent_id: str, run_id: str, part: int, request: Request):
        return _success(await _safe(runtime_service.rsi_result_case(agent_id, run_id, get_desktop_user_id(request), part)))

    @app.get("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/result/human/{checkpoint}/{case}")
    async def rsi_human_case(agent_id: str, run_id: str, checkpoint: int, case: int, request: Request):
        return _success(await _safe(runtime_service.rsi_human_case(
            agent_id, run_id, get_desktop_user_id(request), checkpoint, case)))

    @app.get("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/result/export")
    async def rsi_result_export(agent_id: str, run_id: str, request: Request):
        from .rsi_result_store import result_chunks, result_exists

        root = await _safe(runtime_service.rsi_result_root(agent_id, run_id, get_desktop_user_id(request)))
        if not result_exists(root):
            raise HTTPException(status_code=404, detail="RSI result not found")
        return StreamingResponse(result_chunks(root), media_type="application/json")

    @app.post("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/resume")
    async def rsi_resume(agent_id: str, run_id: str, request: Request, options: RsiResumeOptions | None = None):
        if options and options.upgrade_evaluation_validation:
            return _success(await _safe(runtime_service.resume_rsi(agent_id, run_id,
                get_desktop_user_id(request), upgrade_evaluation_validation=True)))
        if options and options.upgrade_call_isolation:
            return _success(await _safe(runtime_service.resume_rsi(agent_id, run_id,
                get_desktop_user_id(request), upgrade_call_isolation=True)))
        return _success(await _safe(runtime_service.resume_rsi(agent_id, run_id, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/resume-tests")
    async def rsi_resume_tests(agent_id: str, run_id: str, request: Request):
        return _success(await _safe(runtime_service.resume_rsi_tests(agent_id, run_id, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/runs/{run_id}/cancel")
    async def rsi_cancel(agent_id: str, run_id: str, request: Request):
        return _success(await _safe(runtime_service.cancel_rsi(agent_id, run_id, get_desktop_user_id(request))))

    @app.get("/api/v2/agents/{agent_id}/rsi/versions/{version_id}")
    async def rsi_version(agent_id: str, version_id: str, request: Request, overview: bool = False):
        return _success(await _safe(runtime_service.rsi_version(
            agent_id, version_id, get_desktop_user_id(request), overview=overview)))

    @app.post("/api/v2/agents/{agent_id}/rsi/versions/{version_id}/apply")
    async def rsi_apply(agent_id: str, version_id: str, value: RsiApply, request: Request):
        return _success(await _safe(runtime_service.apply_rsi_version(agent_id, version_id, value, get_desktop_user_id(request))))

    @app.post("/api/v2/agents/{agent_id}/rsi/versions/{version_id}/save-as-agent")
    async def rsi_save_as_agent(agent_id: str, version_id: str, value: RsiSaveAs, request: Request):
        return _success(await _safe(save_rsi_version_as_agent(
            runtime_service, agent_id, version_id, value, get_desktop_user_id(request)
        )))

    @app.get("/api/v2/agents/{agent_id}/skills")
    async def list_skills(agent_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.list_skills(agent_id, get_desktop_user_id(request))
            )
        )

    @app.delete("/api/v2/agents/{agent_id}")
    async def delete_agent(agent_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.delete_agent(agent_id, get_desktop_user_id(request))
            )
        )

    @app.get("/api/v2/agents/{agent_id}/settings")
    async def get_agent_settings(agent_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.get_agent_settings(
                    agent_id, get_desktop_user_id(request)
                )
            )
        )

    @app.patch("/api/v2/agents/{agent_id}/settings")
    async def patch_agent_settings(
        agent_id: str, patch: AgentSettingsPatch, request: Request
    ):
        return _success(
            await _safe(
                runtime_service.patch_agent_settings(
                    agent_id, patch, get_desktop_user_id(request)
                )
            )
        )

    @app.get("/api/v2/tools")
    async def list_tools(request: Request, lang: str | None = None):
        return _success(
            await _safe(
                runtime_service.list_tools(
                    get_desktop_user_id(request),
                    language=lang or request.headers.get("accept-language"),
                )
            )
        )

    @app.get("/api/v2/skills")
    async def list_skill_catalog(request: Request):
        return _success(
            await _safe(
                runtime_service.list_skill_catalog(get_desktop_user_id(request))
            )
        )

    @app.get("/api/v2/skills/{skill_name}/content")
    async def get_skill_content(skill_name: str, request: Request):
        return _success(
            await _safe(
                runtime_service.get_skill_content(
                    skill_name,
                    get_desktop_user_id(request),
                )
            )
        )

    @app.delete("/api/v2/skills/{skill_name}")
    async def delete_skill(skill_name: str, request: Request):
        return _success(
            await _safe(
                runtime_service.delete_skill(
                    skill_name,
                    get_desktop_user_id(request),
                )
            )
        )

    @app.post("/api/v2/skills/import-folder")
    async def import_skill_folder(
        value: SkillFolderImportRequest,
        request: Request,
    ):
        return _success(
            await _safe(
                runtime_service.import_skill_folder(
                    value.path,
                    get_desktop_user_id(request),
                )
            )
        )

    @app.get("/api/v2/model-providers")
    async def list_model_providers(request: Request):
        return _success(
            await _safe(
                runtime_service.list_model_providers(get_desktop_user_id(request))
            )
        )

    @app.post("/api/v2/model-providers")
    async def create_model_provider(value: ModelProviderCreate, request: Request):
        return _success(
            await _safe(
                runtime_service.create_model_provider(
                    value, get_desktop_user_id(request)
                )
            )
        )

    @app.post("/api/v2/model-providers/verify-capabilities")
    async def verify_new_model_provider_capabilities(
        value: ModelProviderCreate, request: Request, stream: bool = False
    ):
        user_id = get_desktop_user_id(request)
        if stream:
            return _stream_model_probe(
                lambda: runtime_service.verify_model_provider_capabilities(value, user_id)
            )
        return _success(
            await _safe(
                runtime_service.verify_model_provider_capabilities(
                    value,
                    get_desktop_user_id(request),
                )
            )
        )

    @app.get("/api/v2/model-providers/{provider_id}/api-key")
    async def reveal_model_provider_api_key(provider_id: str, request: Request):
        data = await _safe(
            runtime_service.reveal_model_provider_api_key(
                provider_id, get_desktop_user_id(request)
            )
        )
        return JSONResponse(
            _success(data),
            headers={"Cache-Control": "no-store"},
        )

    @app.patch("/api/v2/model-providers/{provider_id}")
    async def patch_model_provider(
        provider_id: str, patch: ModelProviderPatch, request: Request
    ):
        return _success(
            await _safe(
                runtime_service.patch_model_provider(
                    provider_id, patch, get_desktop_user_id(request)
                )
            )
        )

    @app.post("/api/v2/model-providers/{provider_id}/verify-capabilities")
    async def verify_existing_model_provider_capabilities(
        provider_id: str, value: ModelProviderPatch, request: Request,
        stream: bool = False,
    ):
        user_id = get_desktop_user_id(request)
        if stream:
            return _stream_model_probe(
                lambda: runtime_service.verify_model_provider_capabilities(
                    value, user_id, provider_id=provider_id
                )
            )
        return _success(
            await _safe(
                runtime_service.verify_model_provider_capabilities(
                    value,
                    get_desktop_user_id(request),
                    provider_id=provider_id,
                )
            )
        )

    @app.delete("/api/v2/model-providers/{provider_id}")
    async def delete_model_provider(provider_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.delete_model_provider(
                    provider_id, get_desktop_user_id(request)
                )
            )
        )

    @app.get("/api/v2/mcp-connections")
    async def list_mcp_connections(request: Request):
        return _success(
            await _safe(
                runtime_service.list_mcp_connections(get_desktop_user_id(request))
            )
        )

    @app.post("/api/v2/mcp-connections")
    async def add_mcp_connection(value: MCPConnectionRequest, request: Request):
        return _success(
            await _safe(
                runtime_service.add_mcp_connection(value, get_desktop_user_id(request))
            )
        )

    @app.put("/api/v2/mcp-connections/{server_name}")
    async def update_mcp_connection(
        server_name: str, value: MCPConnectionRequest, request: Request
    ):
        return _success(
            await _safe(
                runtime_service.update_mcp_connection(
                    server_name, value, get_desktop_user_id(request)
                )
            )
        )

    @app.put("/api/v2/mcp-connections/{server_name}/enabled")
    async def set_mcp_connection_enabled(
        server_name: str, enabled: bool, request: Request
    ):
        return _success(
            await _safe(
                runtime_service.set_mcp_connection_enabled(
                    server_name, enabled, get_desktop_user_id(request)
                )
            )
        )

    @app.get("/api/v2/components")
    async def component_inventory(request: Request):
        return _success(
            await _safe(
                runtime_service.component_inventory(get_desktop_user_id(request))
            )
        )

    @app.put("/api/v2/components/{component_id}/selection")
    async def select_component(
        component_id: str, value: ComponentSelectionRequest, request: Request
    ):
        return _success(
            await _safe(
                runtime_service.select_component(
                    component_id, value, get_desktop_user_id(request)
                )
            )
        )

    @app.get("/api/v2/settings")
    async def get_settings():
        value = await runtime_service.get_settings()
        return _success(value.model_dump(mode="json"))

    @app.put("/api/v2/settings")
    async def put_settings(settings: DesktopV2Settings):
        value = await _safe(runtime_service.save_settings(settings))
        return _success(value.model_dump(mode="json"))

    @app.patch("/api/v2/settings")
    async def patch_settings(patch: dict[str, Any]):
        value = await _safe(runtime_service.patch_settings(patch))
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/projects")
    async def add_project(body: ProjectRequest):
        value = await _safe(runtime_service.add_project(body.name, body.path, source=body.source))
        return _success(value.model_dump(mode="json"))

    @app.delete("/api/v2/projects/{project_id}")
    async def remove_project(project_id: str):
        await _safe(runtime_service.remove_project(project_id))
        return _success({"project_id": project_id})

    @app.get("/api/v2/workspaces/tree")
    async def workspace_tree(agent_id: str, workspace_id: str | None = None):
        files = await _safe(runtime_service.workspace_tree(workspace_id, agent_id))
        return _success({"files": files})

    @app.get("/api/v2/workspaces/file")
    async def workspace_file(agent_id: str, path: str, workspace_id: str | None = None):
        content, media_type = await _safe(
            runtime_service.read_file(workspace_id, agent_id, path)
        )
        return RawResponse(content=content, media_type=media_type)

    @app.post("/api/v2/workspaces/upload")
    async def workspace_upload(
        file: UploadFile = File(...),
        agent_id: str = Form(...),
        workspace_id: str | None = Form(None),
    ):
        content = await file.read(_MAX_UPLOAD_BYTES + 1)
        if len(content) > _MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="upload exceeds 64 MiB limit")
        value = await _safe(
            runtime_service.upload(
                workspace_id, agent_id, file.filename or "attachment", content
            )
        )
        return _success(value)

    def terminal_session(session_id: str, request: Request):
        try:
            return terminals.get(session_id, get_desktop_user_id(request))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v2/terminals")
    async def create_terminal(body: TerminalCreateRequest, request: Request):
        workspace = await _safe(
            runtime_service.workspace_root(body.workspace_id, body.agent_id)
        )
        session = await _safe(
            terminals.create(
                owner_id=get_desktop_user_id(request),
                cwd=workspace,
                columns=body.columns,
                rows=body.rows,
            )
        )
        return _success(session.snapshot())

    @app.get("/api/v2/terminals/{session_id}/events")
    async def terminal_events(
        session_id: str,
        request: Request,
        after_sequence: int = 0,
    ):
        session = terminal_session(session_id, request)

        async def response_stream():
            async for event in session.events(max(0, after_sequence)):
                yield json.dumps(event, ensure_ascii=False) + "\n"

        return StreamingResponse(
            response_stream(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v2/terminals/{session_id}/input")
    async def terminal_input(
        session_id: str,
        body: TerminalInputRequest,
        request: Request,
    ):
        session = terminal_session(session_id, request)
        try:
            data = base64.b64decode(body.data, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail="terminal input must be valid base64",
            ) from exc
        await _safe(session.write(data))
        return _success({"accepted": len(data)})

    @app.post("/api/v2/terminals/{session_id}/resize")
    async def terminal_resize(
        session_id: str,
        body: TerminalResizeRequest,
        request: Request,
    ):
        session = terminal_session(session_id, request)
        await _safe(session.resize(body.columns, body.rows))
        return _success(
            {
                "columns": session.columns,
                "rows": session.rows,
            }
        )

    @app.delete("/api/v2/terminals/{session_id}")
    async def close_terminal(session_id: str, request: Request):
        terminal_session(session_id, request)
        await _safe(terminals.close_session(session_id, get_desktop_user_id(request)))
        return _success({"session_id": session_id})

    if hasattr(runtime_service, "desktop_plugins"):
        app.include_router(plugin_router(runtime_service.desktop_plugins, get_desktop_user_id))

    @app.post("/api/v2/runs/stream")
    async def run_stream(body: DesktopRunRequest, request: Request):
        stream = runtime_service.run_events(body, get_desktop_user_id(request))
        try:
            first = await _safe(anext(stream))
        except (ValueError, RuntimeError, FileNotFoundError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def response_stream():
            yield first
            async for item in stream:
                yield item

        return StreamingResponse(
            response_stream(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v2/sessions")
    async def list_sessions(request: Request):
        return _success(
            await _safe(runtime_service.list_sessions(get_desktop_user_id(request)))
        )

    @app.get("/api/v2/tasks")
    async def list_background_tasks(request: Request, source_session_id: str | None = None,
                                    state: str | None = None, cursor: str | None = None,
                                    limit: int = Query(50, ge=1, le=100)):
        user_id = get_desktop_user_id(request)
        await runtime_service.start()
        sessions = (source_session_id,) if source_session_id else tuple(
            value.session_id for value in await runtime_service._authorized_indexed_sessions(user_id)
        )
        tasks = BackgroundTasks(runtime_service.runtime)
        return _success(await _safe(tasks.page(sessions, runtime_service._context(user_id),
                                               state=state, cursor=cursor, limit=limit)))

    @app.get("/api/v2/tasks/{task_id}")
    async def background_task(task_id: str, request: Request):
        await runtime_service.start()
        return _success(await _safe(BackgroundTasks(runtime_service.runtime).detail(
            task_id, runtime_service._context(get_desktop_user_id(request)), include_result=True,
        )))

    @app.get("/api/v2/tasks/{task_id}/events")
    async def background_task_events(task_id: str, request: Request, after: int = Query(0, ge=0),
                                     limit: int = Query(100, ge=1, le=500)):
        await runtime_service.start()
        return _success(await _safe(BackgroundTasks(runtime_service.runtime).events(
            task_id, runtime_service._context(get_desktop_user_id(request)), after=after, limit=limit,
        )))

    @app.post("/api/v2/tasks/{task_id}/instructions")
    async def background_task_instruction(task_id: str, body: BackgroundTaskInstruction, request: Request):
        await runtime_service.start()
        return _success(await _safe(BackgroundTasks(runtime_service.runtime).steer(
            task_id, body.text, body.request_id, runtime_service._context(get_desktop_user_id(request)),
        )))

    @app.get("/api/v2/tasks/{task_id}/artifacts/{artifact_id}")
    async def background_task_artifact(task_id: str, artifact_id: str, request: Request):
        await runtime_service.start()
        reference, content = await _safe(BackgroundTasks(runtime_service.runtime).artifact(
            task_id, artifact_id, runtime_service._context(get_desktop_user_id(request)),
        ))
        return StreamingResponse(content, media_type="application/octet-stream",
                                 headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(reference.name, safe='')}",
                                          "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/api/v2/tasks/{task_id}/stop")
    async def stop_background_task(task_id: str, body: BackgroundTaskStop, request: Request):
        await runtime_service.start()
        return _success(await _safe(BackgroundTasks(runtime_service.runtime).stop(
            task_id, body.request_id, runtime_service._context(get_desktop_user_id(request)),
        )))

    @app.post("/api/v2/tasks/{task_id}/reply")
    async def reply_background_task(task_id: str, body: BackgroundTaskReply, request: Request):
        await runtime_service.start()
        user_id = get_desktop_user_id(request)
        await _safe(BackgroundTasks(runtime_service.runtime).detail(task_id, runtime_service._context(user_id)))
        receipt = await _safe(runtime_service.reply_interaction(
            task_id, body.expected.interaction_id, body.decision, body.payload, user_id,
            expected=body.expected.model_dump(mode="json"),
        ))
        if receipt.error is not None:
            raise HTTPException(status_code=409, detail=receipt.error.model_dump(mode="json"))
        return _success(receipt.model_dump(mode="json"))

    @app.get("/api/v2/usage/overview")
    async def usage_overview(
        request: Request,
        days: int = 30,
        timezone_offset_minutes: int = 0,
    ):
        return _success(
            await _safe(
                runtime_service.usage_overview(
                    get_desktop_user_id(request),
                    days=days,
                    timezone_offset_minutes=timezone_offset_minutes,
                )
            )
        )

    @app.get("/api/v2/sessions/{session_id}")
    async def get_session(session_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.session_snapshot(
                    session_id, get_desktop_user_id(request)
                )
            )
        )

    @app.delete("/api/v2/sessions/{session_id}")
    async def delete_session(session_id: str, request: Request):
        await _safe(
            runtime_service.delete_session(session_id, get_desktop_user_id(request))
        )
        return _success()

    @app.get("/api/v2/sessions/{session_id}/openui")
    async def openui_surfaces(session_id: str, request: Request):
        return _success(await _safe(runtime_service.openui_surfaces(session_id, get_desktop_user_id(request))))

    @app.get("/api/v2/sessions/{session_id}/openui/{surface_id}/pptx")
    async def openui_pptx(session_id: str, surface_id: str, request: Request, revision: int, dark: bool = False):
        from .openui_slides import export_deck
        surfaces = await _safe(runtime_service.openui_surfaces(session_id, get_desktop_user_id(request)))
        surface = next((s for s in surfaces if s["surface_id"] == surface_id), None)
        if surface is None:
            raise HTTPException(404, "Presentation not found")
        if surface["revision"] != revision:
            raise HTTPException(409, "Presentation changed; reopen it before exporting")
        try:
            data = await asyncio.to_thread(export_deck, surface["tree"], dark=dark)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return _success({"filename": "sage-presentation.pptx", "base64": base64.b64encode(data).decode()})

    @app.get("/api/v2/sessions/{session_id}/runs")
    async def list_session_runs(session_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.session_runs(session_id, get_desktop_user_id(request))
            )
        )

    @app.get("/api/v2/sessions/{session_id}/tree")
    async def get_session_tree(session_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.session_tree(session_id, get_desktop_user_id(request))
            )
        )

    @app.get("/api/v2/sessions/{session_id}/tree/events")
    async def subscribe_session_tree(session_id: str, request: Request):
        return StreamingResponse(
            runtime_service.subscribe_session_tree(
                session_id, get_desktop_user_id(request)
            ),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v2/sessions/{session_id}/commit-proposals")
    async def list_session_commit_proposals(session_id: str, request: Request):
        return _success(
            await _safe(
                runtime_service.session_commit_proposals(
                    session_id, get_desktop_user_id(request)
                )
            )
        )

    @app.post("/api/v2/runs/{run_id}/commit-proposals")
    async def propose_session_commit(run_id: str, request: Request):
        value = await _safe(
            runtime_service.propose_session_commit(run_id, get_desktop_user_id(request))
        )
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/session-commit-proposals/{proposal_id}/publish")
    async def publish_session_commit(
        proposal_id: str,
        body: PublishSessionCommitRequest,
        request: Request,
    ):
        value = await _safe(
            runtime_service.publish_session_commit(
                proposal_id,
                body.merge_strategy,
                get_desktop_user_id(request),
            )
        )
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/session-commit-proposals/{proposal_id}/reject")
    async def reject_session_commit(
        proposal_id: str,
        body: RejectSessionCommitRequest,
        request: Request,
    ):
        value = await _safe(
            runtime_service.reject_session_commit(
                proposal_id,
                body.reason,
                get_desktop_user_id(request),
            )
        )
        return _success(value.model_dump(mode="json"))

    @app.get("/api/v2/sessions/{session_id}/events")
    async def list_session_events(
        session_id: str,
        request: Request,
        after_sequence: int = 0,
        limit: int | None = None,
    ):
        return _success(
            await _safe(
                runtime_service.session_events(
                    session_id,
                    get_desktop_user_id(request),
                    after_sequence=after_sequence,
                    limit=limit,
                )
            )
        )

    @app.get("/api/v2/sessions/{session_id}/event-page")
    async def read_session_event_page(
        session_id: str,
        request: Request,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 500,
    ):
        return _success(await _safe(runtime_service.session_event_page(
            session_id, get_desktop_user_id(request), after_sequence=after_sequence,
            before_sequence=before_sequence, limit=limit,
        )))

    @app.get("/api/v2/sessions/{session_id}/history-metadata")
    async def read_session_history_metadata(session_id: str, request: Request):
        return _success(await _safe(runtime_service.session_history_metadata(
            session_id, get_desktop_user_id(request),
        )))

    @app.get("/api/v2/session-tool-activity")
    async def read_session_tool_activity(
        request: Request,
        session_ids: list[str] = Query(),
        tool_name: str | None = None,
        path: str | None = None,
        state: str | None = None,
        limit: int = 100,
    ):
        return _success(await _safe(runtime_service.session_tool_activity(
            session_ids, get_desktop_user_id(request), tool_name=tool_name,
            path=path, state=state, limit=limit,
        )))

    @app.get("/api/v2/sessions/{session_id}/llm-requests")
    async def list_llm_requests(
        session_id: str, request: Request, run_id: str | None = None
    ):
        return _success(
            await _safe(
                runtime_service.list_llm_requests(
                    session_id,
                    get_desktop_user_id(request),
                    run_id=run_id,
                )
            )
        )

    @app.get("/api/v2/sessions/{session_id}/runs/{run_id}/llm-requests/{request_id}")
    async def get_llm_request(
        session_id: str, run_id: str, request_id: str, request: Request
    ):
        return _success(
            await _safe(
                runtime_service.get_llm_request(
                    session_id,
                    run_id,
                    request_id,
                    get_desktop_user_id(request),
                )
            )
        )

    @app.get("/api/v2/runs/{run_id}")
    async def get_run(run_id: str, request: Request):
        return _success(
            await _safe(runtime_service.snapshot(run_id, get_desktop_user_id(request)))
        )

    @app.get("/api/v2/runs/{run_id}/events")
    async def subscribe_events(
        run_id: str,
        request: Request,
        after_sequence: int = 0,
        preview_sequence: int = 0,
        preview_epoch: str | None = None,
    ):
        return StreamingResponse(
            runtime_service.subscribe_events(
                run_id,
                after_sequence,
                get_desktop_user_id(request),
                preview_sequence=preview_sequence,
                preview_epoch=preview_epoch,
            ),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v2/runs/{run_id}/pause")
    async def pause_run(run_id: str, request: Request):
        value = await _safe(runtime_service.pause(run_id, get_desktop_user_id(request)))
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/runs/{run_id}/resume")
    async def resume_run(run_id: str, request: Request):
        value = await _safe(
            runtime_service.resume(run_id, get_desktop_user_id(request))
        )
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request):
        value = await _safe(
            runtime_service.cancel(run_id, get_desktop_user_id(request))
        )
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/runs/{run_id}/steer")
    async def steer_run(run_id: str, body: SteerRequest, request: Request):
        value = await _safe(
            runtime_service.steer(
                run_id,
                body.turn_id,
                body.text,
                get_desktop_user_id(request),
                content=body.content,
            )
        )
        return _success(value.model_dump(mode="json"))

    @app.post("/api/v2/runs/{run_id}/interactions/reply")
    async def reply_interaction(
        run_id: str, body: InteractionReplyRequest, request: Request
    ):
        value = await _safe(
            runtime_service.reply_interaction(
                run_id,
                body.interaction_id,
                body.decision,
                body.payload,
                get_desktop_user_id(request),
            )
        )
        return _success(value.model_dump(mode="json"))

    return app
