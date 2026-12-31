"""HTTP endpoints for conversation runs, threads, and pending approvals."""

import errno
import asyncio
import sqlite3
from tempfile import SpooledTemporaryFile
from typing import Annotated, Literal

import httpx
from anyio import fail_after
from sqlalchemy.exc import SQLAlchemyError
from ag_ui.core import RunAgentInput
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.v2.server.catalog.run_profiles import ProfileName, profile_error
from app.v2.server.conversations import external_runs as access, session_messages
from app.v2.server.conversations.agui.mapping import validate_agui_id
from app.v2.server.conversations.records import require_owned_thread
from app.v2.server.identity.external import authorize_external_agent
from app.v2.server.identity.keys import ApiKeyRecord
from app.v2.server.conversations.cleanup import (
    delete_external_session, delete_tenant_data, finish_file_operation, require_idle,
    reject_local_workspace_drive,
)
from app.v2.server.observability.evidence_storage import EvidenceExportTooLarge
from app.v2.server.observability.logging import get_logger
from app.v2.server.routers.deps import (
    AdminUser,
    ChatCallerDep,
    ConversationDep,
    CurrentUser,
    HostDep,
    ReadUser,
    PackageDep,
)
from app.v2.server.routers.files import download_response, file_operation
from app.v2.server.routers.render import error_payload, error_response, success
from app.v2.server.routers.schemas.common import AUTH_ERRORS, VALIDATION_ERRORS, ApiResponse, ErrorBody
from app.v2.server.routers.schemas.conversations import (
    AgentRunBody,
    ThreadEventPage,
    ThreadRunTiming,
    ThreadPublic, ThreadListPage,
    ThreadResumeBody,
    ThreadCancelBody,
    ThreadSteerBody,
)
from app.v2.server.storage.downloads import (
    ArchiveBytesExceeded, ArchiveEntriesExceeded, SnapshotChangedError,
    prepare_download, prepare_session_export, workspace_version,
)
from app.v2.server.storage.external_workspaces import (
    MAX_AUDIO_FILE_BYTES,
    MAX_BINARY_BYTES,
    delete_workspace_path,
    import_workspace_file,
    import_workspace_files,
    replace_workspace_files,
    workspace_parts,
)
from app.v2.server.storage.user_preferences import MAX_USER_PREFERENCES_BYTES, user_preferences
from app.v2.server.storage.workspace_metadata import (
    MAX_LIST_DEPTH, MAX_STAT_PATHS, directory_parts, inspect_parts,
    list_workspace_files, stat_workspace_files,
)
from sagents.v2.agent.management import AgentPackageBundle
from sagents.v2.agent.multi_agent.background import BackgroundTaskInstruction, BackgroundTaskReply, BackgroundTaskStop, BackgroundTasks
from sagents.v2.concurrency import auxiliary_capacity
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.runtime.observability.contracts import DiagnosticEvidenceSource
from urllib.parse import quote

agent_router = APIRouter(prefix="/api", tags=["agent"], responses=AUTH_ERRORS)
thread_router = APIRouter(
    prefix="/api/threads",
    tags=["threads"],
    responses={**AUTH_ERRORS, 404: {"description": "thread not found"}},
)
approval_router = APIRouter(
    prefix="/api/approvals", tags=["approvals"], responses=AUTH_ERRORS
)
download_router = APIRouter(tags=["files"])
_DIAGNOSTIC_EXPORT_TIMEOUT_SECONDS = 30
external_router = APIRouter(
    prefix="/api/agents/{agent_id}", tags=["agent-runs"],
    responses=VALIDATION_ERRORS,
)


@agent_router.post(
    "/agent",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "AG-UI 0.1.19 SSE event stream",
        },
        404: {"model": ErrorBody, "description": "thread not found"},
        422: {"model": ErrorBody, "description": "invalid run input"},
    },
)
async def run_agent(
    body: AgentRunBody,
    request: Request,
    caller: ChatCallerDep,
    service: ConversationDep,
):
    last_event_id = (request.headers.get("last-event-id") or "").strip() or None
    stream = await service.start(
        body.to_agui(), user_id=caller.user_id,
        agent_id=caller.agent_id, last_event_id=last_event_id, api_key=caller.api_key,
        notification_connection_id=body.notification_connection_id,
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Sage-AG-UI-Replay": "session-store",
        },
    )




class PackageRunBody(AgentRunBody):
    agent_package: AgentPackageBundle

    def to_agui(self):
        payload = self.model_dump(exclude={"session_id", "agent_package", "notification_connection_id"})
        payload["forwardedProps"] = {**self.forwardedProps,
            "agentId": self.agent_package.manifest.entrypoint.agent}
        return RunAgentInput.model_validate(payload)


@agent_router.post("/agent-package", response_class=StreamingResponse)
async def run_agent_package(body: PackageRunBody, request: Request,
                            user: CurrentUser, host: HostDep, service: ConversationDep, management: PackageDep):
    context = host.contexts.for_user(user.user_id)
    from app.v2.server.routers.packages import result
    await result(management.authorize_package("run", body.agent_package, context))
    stream = await service.start(body.to_agui(), user_id=user.user_id,
        package=body.agent_package,
        notification_connection_id=body.notification_connection_id,
        last_event_id=(request.headers.get("last-event-id") or "").strip() or None)
    return StreamingResponse(stream, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
        "X-Sage-AG-UI-Replay": "session-store",
    })


@thread_router.get("", response_model=ApiResponse[ThreadListPage])
async def list_threads(user: ReadUser, service: ConversationDep,
                       limit: int = Query(50, ge=1, le=200), cursor: str | None = Query(None, max_length=2048),
                       search: str = Query("", max_length=512), agent_id: str = Query("", max_length=191)):
    page = await service.list_threads(user.user_id, limit=limit, cursor=cursor, search=search, agent_id=agent_id)
    return success(page.model_dump(mode="json"))


@agent_router.get("/tasks")
async def list_background_tasks(user: ReadUser, service: ConversationDep, source_session_id: str | None = None,
                                state: str | None = None, cursor: str | None = None,
                                limit: int = Query(50, ge=1, le=100)):
    sessions = []
    if source_session_id:
        record = require_owned_thread(await service.threads.find(source_session_id), user.user_id)
        sessions.append(record.thread_id)
    else:
        thread_cursor = None
        while True:
            page = await service.threads.scan(user_id=user.user_id, limit=100, cursor=thread_cursor)
            sessions.extend(item.thread_id for item in page.items)
            thread_cursor = page.next_cursor
            if not thread_cursor:
                break
    return success(await BackgroundTasks(service.application.runtime).page(
        sessions, service.context_for(user.user_id), state=state, cursor=cursor, limit=limit,
    ))


@agent_router.get("/tasks/{task_id}")
async def background_task(task_id: str, user: ReadUser, service: ConversationDep):
    return success(await BackgroundTasks(service.application.runtime).detail(
        task_id, service.context_for(user.user_id), include_result=True,
    ))


@agent_router.get("/tasks/{task_id}/events")
async def background_task_events(task_id: str, user: ReadUser, service: ConversationDep,
                                 after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    return success(await BackgroundTasks(service.application.runtime).events(
        task_id, service.context_for(user.user_id), after=after, limit=limit,
    ))


@agent_router.post("/tasks/{task_id}/instructions")
async def background_task_instruction(task_id: str, body: BackgroundTaskInstruction, user: CurrentUser,
                                      service: ConversationDep):
    return success(await BackgroundTasks(service.application.runtime).steer(
        task_id, body.text, body.request_id, service.context_for(user.user_id),
    ))


@agent_router.get("/tasks/{task_id}/artifacts/{artifact_id}")
async def background_task_artifact(task_id: str, artifact_id: str, user: ReadUser, service: ConversationDep):
    reference, content = await BackgroundTasks(service.application.runtime).artifact(
        task_id, artifact_id, service.context_for(user.user_id),
    )
    return StreamingResponse(content, media_type="application/octet-stream",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(reference.name, safe='')}",
                                      "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@agent_router.post("/tasks/{task_id}/stop")
async def stop_background_task(task_id: str, body: BackgroundTaskStop, user: CurrentUser, service: ConversationDep):
    return success(await BackgroundTasks(service.application.runtime).stop(
        task_id, body.request_id, service.context_for(user.user_id),
    ))


@agent_router.post("/tasks/{task_id}/reply")
async def reply_background_task(task_id: str, body: BackgroundTaskReply, user: CurrentUser, service: ConversationDep):
    context = service.context_for(user.user_id)
    task = await BackgroundTasks(service.application.runtime).detail(task_id, context)
    await service.runs.resume_detached_run(
        task_id, context, user_id=user.user_id, session_id=task["session_id"],
        label="background-delegation", expected=body.expected.model_dump(mode="json"),
        decide=lambda interaction: (body.decision, body.payload)
        if body.decision in interaction.allowed_decisions else None,
    )
    return success({"task_id": task_id, "accepted": True})


@thread_router.get("/{thread_id}", response_model=ApiResponse[ThreadPublic])
async def get_thread(thread_id: str, user: ReadUser, host: HostDep):
    from app.v2.server.conversations.records import require_owned_thread
    record = require_owned_thread(await host.threads.find(thread_id), user.user_id)
    return success(record.model_dump(mode="json"))


@thread_router.get("/{thread_id}/package")
async def get_thread_package(thread_id: str, user: ReadUser, service: ConversationDep):
    return success(await service.package_for_thread(thread_id, user.user_id))


@thread_router.get("/{thread_id}/events", response_model=ApiResponse[ThreadEventPage])
async def get_thread_events(
    thread_id: str,
    user: ReadUser,
    service: ConversationDep,
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int | None = Query(
        default=None,
        ge=0,
        description="Session sequence already delivered. Omit for the newest page.",
    ),
):
    return success(
        await service.events(thread_id, user.user_id, limit=limit, offset=offset)
    )


@thread_router.get("/{thread_id}/runs/{run_id}/timing", response_model=ApiResponse[ThreadRunTiming])
async def get_thread_run_timing(
    thread_id: str, run_id: str, user: ReadUser, host: HostDep, service: ConversationDep,
):
    validate_agui_id(thread_id, field="threadId")
    validate_agui_id(run_id, field="runId")
    require_owned_thread(await service.threads.find(thread_id), user.user_id)
    run = await service.session_access.get_run(run_id, service.context_for(user.user_id))
    if run.session_id != thread_id:
        raise HTTPException(404, "run not found")
    timing = None
    if run.state in TERMINAL_RUN_STATES and host.observability is not None:
        try:
            async with asyncio.timeout(30):
                timing = await host.observability.run_timing(
                    session_id=thread_id, run_id=run.run_id,
                    start=run.created_at.timestamp(), end=utc_now().timestamp(),
                )
        except (OSError, sqlite3.Error, SQLAlchemyError, httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError) as exc:
            raise HTTPException(503, "耗时记录暂不可用") from exc
        if timing is not None and timing["state"] != run.state.value:
            timing = None
    return success(ThreadRunTiming(state=run.state, timing=timing).model_dump(mode="json"))


@thread_router.post(
    "/{thread_id}/resume",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "AG-UI 0.1.19 SSE event stream",
        },
        409: {"description": "thread is not waiting for input"},
        422: {"description": "decision not offered by the pending question"},
    },
)
async def resume_thread(
    thread_id: str,
    body: ThreadResumeBody,
    request: Request,
    user: CurrentUser,
    service: ConversationDep,
):
    """Answer a waiting thread and stream the work the answer releases."""
    last_event_id = (request.headers.get("last-event-id") or "").strip() or None
    stream = await service.resume(
        thread_id,
        run_id=body.runId,
        user_id=user.user_id,
        decision=body.decision,
        payload=body.payload,
        last_event_id=last_event_id,
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Sage-AG-UI-Replay": "session-store",
        },
    )


@thread_router.post("/{thread_id}/cancel")
async def cancel_thread_run(
    thread_id: str,
    body: ThreadCancelBody,
    user: CurrentUser,
    service: ConversationDep,
):
    return success(await service.cancel(thread_id, run_id=body.runId, user_id=user.user_id))


@thread_router.post("/{thread_id}/steer")
async def steer_thread_run(
    thread_id: str,
    body: ThreadSteerBody,
    user: CurrentUser,
    service: ConversationDep,
):
    return success(await service.steer(
        thread_id, run_id=body.runId, user_id=user.user_id,
        message_id=body.messageId, text=body.text,
    ))


@thread_router.delete("/{thread_id}", response_model=ApiResponse[None])
async def delete_thread(thread_id: str, user: CurrentUser, service: ConversationDep):
    await service.delete(thread_id, user.user_id, admin=user.role == "admin")
    return success()


@thread_router.get("/{thread_id}/result")
async def get_thread_result(
    thread_id: str,
    caller: ChatCallerDep,
    service: ConversationDep,
    run_id: str | None = Query(default=None, alias="runId", min_length=1, max_length=128),
):
    result = await service.result(
        user_id=caller.user_id, agent_id=caller.agent_id,
        session_id=thread_id, run_id=run_id,
    )
    return success(result)


@download_router.get("/api/threads/{thread_id}/download")
async def session_download(thread_id: str, user: AdminUser, host: HostDep, service: ConversationDep):
    record = await host.threads.find(thread_id)
    if record is None:
        raise HTTPException(404, "thread not found")
    # Validate the persisted Session owner before resolving its storage directory.
    await service.session_access.get_session(
        thread_id, service.context_for(record.user_id)
    )
    binding = await host.threads.binding(thread_id)
    if binding is not None and (
        binding.owner_id != record.user_id or binding.agent_id != record.agent_id
    ):
        raise HTTPException(404, "thread not found")
    context = service.context_for(record.user_id)
    runs = await service.session_access.list_session_runs(thread_id, context)
    for run in runs:
        command = await service.session_access.get_start_command(run.run_id, context)
        tenant = command.config.metadata.get("server_v2.workspace_user_id")
        if run.session_id != thread_id or command.agent_id != record.agent_id or (
            binding is not None and tenant is not None and tenant != binding.tenant_id
        ):
            raise HTTPException(404, "thread not found")
    run_ids = {run.run_id for run in runs}
    source: DiagnosticEvidenceSource | None = host.observability
    if source is None or not getattr(host.diagnostics, "available", False):
        raise HTTPException(409, "当前观测插件不支持诊断查询")
    return download_response(await _prepare_diagnostic_download(source, thread_id, run_ids))


async def _prepare_diagnostic_download(source: DiagnosticEvidenceSource, thread_id: str, run_ids: set[str]):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DIAGNOSTIC_EXPORT_TIMEOUT_SECONDS
    admitted = False
    abandoned = False

    async def prepare():
        nonlocal admitted
        async with auxiliary_capacity("diagnostic-export"):
            admitted = True
            with fail_after(max(0, deadline - loop.time())):
                evidence = await source.export_evidence(thread_id, run_ids)
            if abandoned:
                return None
            if evidence.get("unavailable"):
                raise HTTPException(503, "诊断数据暂不可用")
            return await file_operation(prepare_session_export, thread_id, run_ids, evidence, wait_for_worker=True)

    def discard(task):
        if not task.cancelled() and task.exception() is None:
            result = task.result()
            if result is not None:
                result[0].close()

    task = asyncio.create_task(prepare())
    try:
        async with asyncio.timeout_at(deadline):
            return await asyncio.shield(task)
    except (TimeoutError, asyncio.CancelledError) as exc:
        # A started worker keeps the memory slot until it exits. A queued
        # request can be cancelled without starting any work after its deadline.
        abandoned = True
        if not admitted:
            task.cancel()
        task.add_done_callback(discard)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise HTTPException(503, "诊断数据暂不可用") from exc
    except NotImplementedError as exc:
        raise HTTPException(409, "当前观测插件不支持诊断查询") from exc
    except EvidenceExportTooLarge as exc:
        raise HTTPException(413, "会话诊断数据超过导出大小限制") from exc
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        raise HTTPException(503, "诊断数据暂不可用") from exc


class ApprovalExpected(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interaction_id: str
    revision: int = Field(ge=0)
    suspension_revision: int = Field(ge=0)
    interaction_revision: int = Field(ge=0)


class ApprovalDecisionBody(BaseModel):
    decision: Literal["approve_once", "deny", "cancel"]
    expected: ApprovalExpected
    payload: dict = Field(default_factory=dict)


class PendingApproval(BaseModel):
    run_id: str
    thread_id: str
    title: str
    interaction: dict
    expires_at: str
    expected: ApprovalExpected


class ApprovalPage(BaseModel):
    items: list[PendingApproval]
    next_cursor: str | None


class ApprovalAccepted(BaseModel):
    session_id: str
    run_id: str
    accepted: bool


@approval_router.get("", response_model=ApiResponse[ApprovalPage])
async def list_approvals(
    user: ReadUser,
    service: ConversationDep,
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
):
    return success(await service.pending_approvals(user.user_id, limit=limit, cursor=cursor))


@approval_router.post("/{run_id}/decisions", response_model=ApiResponse[ApprovalAccepted])
async def decide_approval(
    run_id: str, body: ApprovalDecisionBody,
    user: CurrentUser, service: ConversationDep,
):
    return success(await service.decide_approval(
        run_id, user_id=user.user_id, decision=body.decision,
        payload=body.payload, expected=body.expected.model_dump(),
    ))


def _error(code: str, category: ErrorCategory, message: str) -> SageV2Error:
    return SageV2Error(RuntimeErrorInfo(
        code="server.external_runs." + code, category=category, message=message,
    ))


class Caller:
    def __init__(self, tenant_id: str, agent_id: str, api_key):
        self.tenant_id = tenant_id
        self.agent_id = agent_id
        self.api_key = api_key


async def external_agent_key(request: Request, host: HostDep, agent_id: str) -> ApiKeyRecord:
    return await authorize_external_agent(request, host, agent_id)


TenantHeader = Annotated[str, Header(alias="SAGE-TENANT-ID", min_length=1, max_length=128)]


def _validate_tenant_id(tenant_id: str) -> None:
    if not tenant_id.strip():
        raise _error("invalid_tenant", ErrorCategory.VALIDATION,
                     "tenant ID is required")


async def internal_caller(request: Request, host: HostDep, agent_id: str,
                          tenant_id: TenantHeader) -> Caller:
    _validate_tenant_id(tenant_id)
    return Caller(tenant_id, agent_id, await external_agent_key(request, host, agent_id))


async def workspace_file_key(request: Request, host: HostDep, agent_id: str) -> ApiKeyRecord:
    if len(request.headers.getlist("authorization")) != 1:
        raise _error("invalid_authorization", ErrorCategory.AUTHENTICATION,
                     "exactly one Agent Authorization header is required")
    return await external_agent_key(request, host, agent_id)


async def workspace_file_caller(request: Request, agent_id: str,
                               key: Annotated[ApiKeyRecord, Depends(workspace_file_key)],
                               tenant_id: TenantHeader) -> Caller:
    # Resolve the credential dependency before validating the tenant header.
    _validate_tenant_id(tenant_id)
    if len(request.headers.getlist("sage-tenant-id")) != 1 or "," in tenant_id:
        raise _error("invalid_tenant", ErrorCategory.VALIDATION,
                     "exactly one tenant ID is required")
    return Caller(tenant_id, agent_id, key)


CallerDep = Annotated[Caller, Depends(internal_caller)]
StrictCallerDep = Annotated[Caller, Depends(workspace_file_caller)]


class WorkspaceImport(BaseModel):
    directory: str = Field(min_length=1, max_length=4096)
    files: dict[str, str] = Field(default_factory=dict)
    overwrite: bool = False
    validate_paths: list[str] | None = Field(default=None, min_length=1, max_length=MAX_STAT_PATHS)


class WorkspaceFileInfo(BaseModel):
    path: str
    type: Literal["file", "directory"] | None
    size: int | None


class WorkspaceListing(BaseModel):
    files: list[WorkspaceFileInfo]
    truncated_by_depth: bool


class WorkspaceStatRequest(BaseModel):
    paths: list[Annotated[str, Field(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MAX_STAT_PATHS)


class WorkspaceFileStat(WorkspaceFileInfo):
    exists: bool
    sha256: str | None


class WorkspaceStats(BaseModel):
    files: list[WorkspaceFileStat]


class TenantDataDeletion(BaseModel):
    deleted: Literal[True]


class ExternalRunBody(AgentRunBody):
    interrupt_existing: bool = Field(
        default=False, strict=True, exclude=True,
        validation_alias=AliasChoices("interruptExisting", "interrupt_existing"),
    )
    agentProfile: ProfileName | None = None
    runtimeContext: dict = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def reject_execution_overrides(cls, data):
        if not isinstance(data, dict):
            return data
        if "interruptExisting" in data and "interrupt_existing" in data:
            raise ValueError("Specify interruptExisting only once")
        reserved = {"agentprofile", "runprofiles", "agentmode", "backgrounddelegation", "agentpackage",
                    "modelbindings", "enabledtools", "enabledskills", "executionpolicy", "runconfig"}
        for source in (data, data.get("runtimeContext"), data.get("forwardedProps")):
            if not isinstance(source, dict):
                continue
            for key in source:
                if source is data and key == "agentProfile" and isinstance(source[key], str):
                    continue
                normalized = key.replace("_", "").lower()
                if normalized in reserved or (source is data and normalized in {
                    "package", "model", "models", "permissions", "mode", "profile", "skills", "toolapproval",
                }):
                    raise profile_error("agent_profile_invalid", "Only a top-level agentProfile name is accepted")
        return data

    def to_agui(self) -> RunAgentInput:
        return RunAgentInput.model_validate(self.model_dump(exclude={"agentProfile", "runtimeContext", "session_id", "notification_connection_id"}))


class InteractionReply(BaseModel):
    interaction_id: str = Field(min_length=1, max_length=256)
    decision: str = Field(min_length=1, max_length=128)
    payload: dict = Field(default_factory=dict)
    expected: dict = Field(default_factory=dict)


class UserPreferencesBody(BaseModel):
    text: str = Field(max_length=MAX_USER_PREFERENCES_BYTES)
    revision: str = Field(pattern=r"^(missing|[0-9a-f]{64})$")


async def _workspace_user_preferences(caller: Caller, host, *, text=None, revision=None):
    args = (caller.tenant_id, caller.agent_id)
    if host.workspace_storage is not None:
        operation = host.workspace_storage.user_preferences
    else:
        operation = user_preferences
        args = (host.paths, *args)
    try:
        document = await finish_file_operation(operation, *args, text=text, revision=revision)
    except FileExistsError as exc:
        raise _error("user_preferences_changed", ErrorCategory.CONFLICT,
                     "USER.md changed since it was opened") from exc
    except (ValueError, OverflowError, OSError) as exc:
        raise _error("invalid_user_preferences", ErrorCategory.VALIDATION,
                     "unable to access workspace USER.md") from exc
    return JSONResponse(success(document), headers={"Cache-Control": "private, no-store"})


@external_router.get("/workspace/user-preferences")
async def get_user_preferences(caller: CallerDep, host: HostDep):
    return await _workspace_user_preferences(caller, host)


@external_router.put("/workspace/user-preferences")
async def put_user_preferences(body: UserPreferencesBody, caller: CallerDep, host: HostDep,
                               service: ConversationDep):
    async with service.runs.workspace_guard(caller.tenant_id, caller.agent_id):
        await require_idle(service, caller.tenant_id, caller.agent_id,
                           owner_id=caller.api_key.owner_user_id)
        return await _workspace_user_preferences(caller, host, text=body.text, revision=body.revision)


@external_router.put("/workspace/files")
async def put_workspace_files(body: WorkspaceImport, caller: CallerDep, host: HostDep, service: ConversationDep):
    try:
        async with service.runs.workspace_guard(caller.tenant_id, caller.agent_id):
            paths = body.validate_paths
            validate_only = paths is not None
            if validate_only and (not body.overwrite or body.files):
                raise ValueError("validation requires paths without file contents")
            if body.overwrite:
                if host.workspace_storage is not None:
                    raise ValueError("workspace replacement is unavailable for this provider")
                count = await finish_file_operation(
                    replace_workspace_files, host.paths, caller.tenant_id, caller.agent_id,
                    body.directory, dict.fromkeys(paths, "") if paths is not None else body.files,
                    validate_only=validate_only,
                )
                if not validate_only:
                    host.workspace_indexes.changed(caller.tenant_id, caller.agent_id,
                        [f"{body.directory}/{name}" for name in body.files])
                return success({"directory": body.directory, "file_count": count,
                                "overwrite": True, "validated": validate_only,
                                "audio_file_limit": MAX_AUDIO_FILE_BYTES})
            if host.workspace_storage is not None:
                count = await finish_file_operation(host.workspace_storage.import_files,
                    caller.tenant_id, caller.agent_id, body.directory, body.files)
            else:
                count = await finish_file_operation(import_workspace_files, host.paths,
                                                caller.tenant_id, caller.agent_id,
                                                body.directory, body.files)
    except FileExistsError as exc:
        raise _error("workspace_conflict", ErrorCategory.CONFLICT,
                     "workspace file conflicts with existing data") from exc
    except (ValueError, OSError) as exc:
        raise _error("invalid_workspace", ErrorCategory.VALIDATION,
                     "invalid workspace files") from exc
    host.workspace_indexes.changed(caller.tenant_id, caller.agent_id,
        [f"{body.directory}/{name}" for name in body.files])
    return success({"directory": body.directory, "file_count": count})


async def _workspace_metadata(caller, host, local, remote, *args):
    identity = (caller.tenant_id, caller.agent_id)
    try:
        if host.workspace_storage is None:
            return await asyncio.to_thread(local, host.paths, *identity, *args)
        return await asyncio.to_thread(getattr(host.workspace_storage, remote), *identity, *args)
    except FileNotFoundError as exc:
        raise HTTPException(404, "workspace directory not found") from exc
    except OverflowError as exc:
        raise HTTPException(413, str(exc)) from exc
    except (ValueError, OSError) as exc:
        if isinstance(exc, SnapshotChangedError) or str(exc) in {
            "workspace file changed during stat", "workspace changed during listing",
        }:
            raise HTTPException(503, str(exc)) from exc
        if isinstance(exc, OSError) and exc.errno in {errno.EACCES, errno.EPERM}:
            raise HTTPException(403, "workspace file access denied") from exc
        if isinstance(exc, ValueError) or getattr(exc, "errno", None) in {
            errno.ELOOP, errno.ENOTDIR, errno.ENAMETOOLONG,
        }:
            raise HTTPException(422, "invalid workspace path") from exc
        raise


@external_router.get("/workspace/files", response_model=ApiResponse[WorkspaceListing],
                     responses={**AUTH_ERRORS, 403: {"model": ErrorBody}, 404: {"model": ErrorBody},
                                413: {"model": ErrorBody}, 503: {"model": ErrorBody}})
async def list_agent_workspace_files(
    caller: StrictCallerDep, host: HostDep, response: Response,
    path: str = Query(default="", max_length=4096),
    depth: int = Query(default=1, ge=0, le=MAX_LIST_DEPTH),
):
    try:
        directory_parts(path)
    except ValueError as exc:
        raise HTTPException(422, "invalid workspace path") from exc
    result = await _workspace_metadata(caller, host, list_workspace_files, "list_files", path, depth)
    response.headers["Cache-Control"] = "private, no-store"
    return success(result)


@external_router.post("/workspace/files/stat", response_model=ApiResponse[WorkspaceStats],
                      responses={**AUTH_ERRORS, 403: {"model": ErrorBody},
                                 413: {"model": ErrorBody}, 503: {"model": ErrorBody}})
async def stat_agent_workspace_files(
    body: WorkspaceStatRequest, caller: StrictCallerDep, host: HostDep, response: Response,
):
    try:
        for path in body.paths:
            inspect_parts(path)
    except ValueError as exc:
        raise HTTPException(422, "invalid workspace path") from exc
    result = await _workspace_metadata(caller, host, stat_workspace_files, "stat_files", body.paths)
    response.headers["Cache-Control"] = "private, no-store"
    return success({"files": result})


@external_router.delete("/tenant-data", response_model=ApiResponse[TenantDataDeletion],
                        responses={**AUTH_ERRORS, 403: {"model": ErrorBody}, 409: {"model": ErrorBody},
                                   503: {"model": ErrorBody}})
async def purge_agent_tenant_data(caller: StrictCallerDep, host: HostDep, service: ConversationDep):
    if caller.tenant_id != caller.tenant_id.strip() or "\0" in caller.tenant_id:
        raise HTTPException(422, "invalid tenant ID")
    try:
        await delete_tenant_data(host, service, caller.tenant_id, caller.agent_id,
                                 owner_id=caller.api_key.owner_user_id)
    except Exception as exc:
        if isinstance(exc, SageV2Error) and exc.info.code == "server.workspace.busy":
            raise
        get_logger(__name__).exception("server.tenant_data.cleanup_failed", "tenant data cleanup failed", exc)
        return error_response(status_code=503, message="tenant data cleanup incomplete; retry the request",
                              detail="tenant_data_cleanup_incomplete")
    return success({"deleted": True})


@external_router.get(
    "/workspace/file", response_class=StreamingResponse,
    responses={
        **AUTH_ERRORS,
        200: {"content": {"text/plain": {}, "application/octet-stream": {}}},
        403: {"model": ErrorBody, "description": "Agent or permission mismatch"},
        404: {"model": ErrorBody, "description": "workspace file not found"},
    },
)
async def get_workspace_file(caller: Annotated[Caller, Depends(workspace_file_caller)], host: HostDep,
                             path: str = Query(min_length=1, max_length=4096)):
    try:
        workspace_parts(path)
        if host.workspace_storage is not None:
            prepared = await asyncio.to_thread(
                host.workspace_storage.prepare_download,
                caller.tenant_id, caller.agent_id, path, file_only=True,
            )
        else:
            # Open the tenant and Agent directories with the same no-follow
            # traversal as the file, starting at the server-owned root.
            tenants = host.paths.tenants_root
            workspace = host.paths.workspace_path(caller.tenant_id, caller.agent_id)
            relative = (workspace.relative_to(tenants) / path).as_posix()
            prepared = await asyncio.to_thread(
                prepare_download, tenants, relative, file_only=True, exact_prefix_parts=2,
            )
    except FileNotFoundError as exc:
        raise HTTPException(404, "workspace file not found") from exc
    except SnapshotChangedError as exc:
        raise HTTPException(503, str(exc)) from exc
    except OverflowError as exc:
        raise HTTPException(413, str(exc)) from exc
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EPERM}:
            raise HTTPException(403, "workspace file access denied") from exc
        if exc.errno not in {errno.ELOOP, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ENXIO} and not (
            isinstance(exc, PermissionError) and exc.errno is None
        ):
            raise
        raise HTTPException(422, "invalid workspace file path") from exc
    except ValueError as exc:
        raise HTTPException(422, "invalid workspace file path") from exc
    return download_response(
        prepared,
        media_type="text/plain" if path.lower().endswith(".md") else "application/octet-stream",
        cache_control="private, no-store",
    )


@external_router.put("/workspace/file")
async def put_workspace_file(request: Request, caller: CallerDep, host: HostDep,
                             service: ConversationDep, path: str = Query(max_length=4096)):
    try:
        workspace_parts(path)
        with SpooledTemporaryFile(max_size=1 << 20, mode="w+b") as source:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BINARY_BYTES:
                    raise HTTPException(status_code=413, detail="workspace file quota exceeded")
                # Rollover and disk writes must not block the event loop. Wait
                # for cancelled workers before the context closes their file.
                await finish_file_operation(source.write, chunk)
            await finish_file_operation(source.seek, 0)
            async with service.runs.workspace_guard(caller.tenant_id, caller.agent_id):
                if getattr(host, "workspace_storage", None) is not None:
                    await finish_file_operation(host.workspace_storage.import_file,
                        caller.tenant_id, caller.agent_id, path, source)
                else:
                    await finish_file_operation(import_workspace_file, host.paths,
                                                caller.tenant_id, caller.agent_id, path, source)
    except FileExistsError as exc:
        raise _error("workspace_conflict", ErrorCategory.CONFLICT,
                     "workspace file conflicts with existing data") from exc
    except (ValueError, OSError) as exc:
        raise _error("invalid_workspace", ErrorCategory.VALIDATION,
                     "invalid workspace file") from exc
    host.workspace_indexes.changed(caller.tenant_id, caller.agent_id, [path])
    return success({"path": path})


@external_router.delete("/workspace/files")
async def delete_workspace_files(caller: CallerDep, host: HostDep,
                                 service: ConversationDep,
                                 path: str = Query(min_length=1, max_length=4096),
                                 recursive: bool = False):
    try:
        workspace_parts(path)
    except ValueError:
        return error_response(status_code=422, message="invalid workspace path",
                              detail="invalid_workspace_path")
    reject_local_workspace_drive(service, caller.tenant_id, caller.agent_id)
    async with service.runs.workspace_guard(caller.tenant_id, caller.agent_id):
        await require_idle(service, caller.tenant_id, caller.agent_id, owner_id=caller.api_key.owner_user_id)
        try:
            if host.workspace_storage is not None:
                deleted = await finish_file_operation(host.workspace_storage.delete_path,
                    caller.tenant_id, caller.agent_id, path, recursive=recursive)
            else:
                deleted = await finish_file_operation(
                    delete_workspace_path, host.paths, caller.tenant_id,
                    caller.agent_id, path, recursive=recursive)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
                status, code = 403, "workspace_permission_denied"
            elif exc.errno in {errno.EBUSY, errno.ETXTBSY}:
                status, code = 409, "workspace_busy"
            elif exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                status, code = 422, "invalid_workspace_path"
            elif exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                status, code = 409, "workspace_not_empty"
            else:
                status, code = 500, "workspace_storage_failure"
            return error_response(status_code=status, message=code, detail=code)
        host.workspace_indexes.changed(caller.tenant_id, caller.agent_id, [path])
        return success({"path": path, "deleted": deleted})


@external_router.delete("/sessions/{session_id}")
async def delete_agent_session(session_id: str, caller: CallerDep,
                                service: ConversationDep):
    internal_id = await delete_external_session(
        service, caller.tenant_id, caller.agent_id, session_id)
    return success({"session_id": internal_id})


def _wishseen_feedback_root(host, caller, session_id):
    import re

    if not re.fullmatch(r"wishseen_w_[0-9a-f]{32}", session_id):
        return None
    project = session_id.removeprefix("wishseen_")
    return str(host.paths.workspace_path(caller.tenant_id, caller.agent_id)
               / "projects" / project / "user-uploads" / "feedback")


@external_router.get("/sessions/{session_id}/missing-history-images")
async def missing_history_images(session_id: str, caller: CallerDep, host: HostDep,
                                 service: ConversationDep):
    from sagents.v2.contracts.events import ItemEventData
    from sagents.v2.contracts.items import ImageBlock, MessageItemData
    from sagents.v2.runtime.artifact.images import read_wishseen_feedback, wishseen_history_image_id

    owner, internal_id = await service._scope(caller.tenant_id, caller.agent_id, session_id)
    root = _wishseen_feedback_root(host, caller, session_id)
    if root is None:
        return success([])
    context = service.context_for(owner)
    seen = set()
    cursor = 0
    head = None
    while True:
        page = await service.session_access.read_session_event_page(
            internal_id, context, after_sequence=cursor, limit=100
        )
        if not page.events:
            break
        if head is None:
            head = page.total
        for event in page.events:
            if (event.session_sequence or 0) > head:
                continue
            data = event.data
            if (not isinstance(data, ItemEventData) or data.item is None
                    or data.operation not in {"completed", "snapshot"}):
                continue
            message = data.item.data
            if not isinstance(message, MessageItemData) or message.role != "user":
                continue
            for block in message.content:
                if isinstance(block, ImageBlock):
                    media_id = wishseen_history_image_id(block.uri, caller.tenant_id)
                    if media_id:
                        seen.add(media_id)
        next_cursor = max(event.session_sequence or 0 for event in page.events)
        if next_cursor <= cursor:
            raise RuntimeError("session event page did not advance")
        cursor = next_cursor
        if cursor >= head:
            break

    def missing():
        return [media_id for media_id in sorted(seen)
                if not read_wishseen_feedback(root, media_id, read_data=False)]

    return success(await asyncio.to_thread(missing))


@external_router.get("/sessions/{session_id}/messages")
async def session_message_history(
    session_id: str, caller: StrictCallerDep, service: ConversationDep, response: Response,
    after_sequence: int = Query(0, ge=0), limit: int = Query(64, ge=1, le=200),
):
    """Read one bounded page. The limit counts scanned Session events, including hidden ones."""
    feed = await session_messages.MessageFeed.open(
        service, caller.tenant_id, caller.agent_id, session_id, after_sequence,
    )
    messages = await feed.page(limit)
    response.headers["Cache-Control"] = "private, no-store"
    return success({"messages": messages, "next_sequence": feed.position,
                    "last_sequence": feed.head, "waiting": bool(feed.waiting_for),
                    "has_more": feed.position < feed.head and not feed.waiting_for})


async def _message_response(request, caller, host, service, sessions, after, follow):
    async def check_key():
        await external_agent_key(request, host, caller.agent_id)

    stream = await session_messages.open_stream(
        service, caller, sessions, after, request.headers.get("last-event-id"), follow, check_key,
    )
    return StreamingResponse(stream, media_type="text/event-stream", headers={
        "Cache-Control": "private, no-store", "X-Accel-Buffering": "no",
    })


@external_router.get("/sessions/{session_id}/messages/stream", response_class=StreamingResponse,
                     responses={200: {"content": {"text/event-stream": {}}}})
async def stream_session_messages(
    session_id: str, request: Request, caller: StrictCallerDep, host: HostDep, service: ConversationDep,
    after_sequence: int | None = Query(None, ge=0), follow: bool = True,
):
    """Follow public replies across Runs. Omit the cursor for new messages only."""
    return await _message_response(request, caller, host, service, [session_id],
                                   None if after_sequence is None else [after_sequence], follow)


@external_router.get("/sessions/messages/stream", response_class=StreamingResponse,
                     responses={200: {"content": {"text/event-stream": {}}}})
async def stream_session_batch(
    request: Request, caller: StrictCallerDep, host: HostDep, service: ConversationDep,
    session_id: list[str] = Query(..., min_length=1, max_length=session_messages.MAX_SESSIONS),
    after_sequence: list[int] | None = Query(None, max_length=session_messages.MAX_SESSIONS),
    follow: bool = True,
):
    """Repeat session_id and optional after_sequence in the same order on every reconnect."""
    return await _message_response(request, caller, host, service, session_id, after_sequence, follow)


@external_router.post("/runs", response_class=StreamingResponse)
async def start_run(body: ExternalRunBody, request: Request, caller: CallerDep,
                    host: HostDep, service: ConversationDep,
                    workspace_path: str | None = Query(default=None, max_length=4096)):
    if workspace_path is not None:
        try:
            workspace_path = "/".join(workspace_parts(workspace_path))
        except (ValueError, OSError) as exc:
            raise _error("invalid_workspace", ErrorCategory.VALIDATION,
                         "invalid workspace directory") from exc
    last_event_id = (request.headers.get("last-event-id") or "").strip() or None
    stream = await service.start(body.to_agui(), user_id=caller.tenant_id,
                                 agent_id=caller.agent_id, api_key=caller.api_key,
                                 workspace_directory=workspace_path,
                                 runtime_context=body.runtimeContext, agent_profile=body.agentProfile,
                                 interrupt_existing=body.interrupt_existing,
                                 wishseen_feedback_root=(
                                     _wishseen_feedback_root(host, caller, body.threadId)
                                     if workspace_path == "projects/" + body.threadId.removeprefix("wishseen_")
                                     else None
                                 ),
                                 notification_connection_id=body.notification_connection_id,
                                 last_event_id=last_event_id)
    return StreamingResponse(stream, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
        "X-Sage-AG-UI-Replay": "session-store",
    })


@external_router.get("/runs/{thread_id}/{run_id}")
async def get_run(thread_id: str, run_id: str, caller: CallerDep,
                  service: ConversationDep):
    return success(await access.run_details(service, tenant_id=caller.tenant_id,
                                            agent_id=caller.agent_id,
                                            thread_id=thread_id, run_id=run_id))


@external_router.get("/runs/{thread_id}/{run_id}/metrics")
async def get_run_metrics(thread_id: str, run_id: str, caller: CallerDep,
                          service: ConversationDep):
    return success(await access.run_metrics(service, tenant_id=caller.tenant_id,
                                            agent_id=caller.agent_id,
                                            thread_id=thread_id, run_id=run_id))


@external_router.get(
    "/runs/{thread_id}/{run_id}/recover",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def recover_run(
    thread_id: str,
    run_id: str,
    caller: CallerDep,
    service: ConversationDep,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
):
    stream = await access.recover_run(
        service, tenant_id=caller.tenant_id, agent_id=caller.agent_id,
        thread_id=thread_id, run_id=run_id, last_event_id=(last_event_id or "").strip(),
    )
    return StreamingResponse(stream, media_type="text/event-stream", headers={
        "Cache-Control": "private, no-store", "X-Accel-Buffering": "no",
    })


@external_router.post("/runs/{thread_id}/{run_id}/reply")
async def reply_run(thread_id: str, run_id: str, body: InteractionReply,
                    caller: CallerDep, service: ConversationDep):
    session_id = await access.reply_run(service, tenant_id=caller.tenant_id,
                           agent_id=caller.agent_id, thread_id=thread_id,
                           run_id=run_id, interaction_id=body.interaction_id,
                           decision=body.decision, payload=body.payload,
                           expected=body.expected)
    return success({"session_id": session_id, "accepted": True})


@external_router.post("/runs/{thread_id}/{run_id}/cancel")
async def cancel_run(thread_id: str, run_id: str, caller: CallerDep,
                     service: ConversationDep):
    result = await access.cancel_run(service, tenant_id=caller.tenant_id,
                                        agent_id=caller.agent_id, thread_id=thread_id,
                                        run_id=run_id)
    return success(result)


_RUN_EXPORT_MAX_ENTRIES = 512


async def _run_files(thread_id, run_id, caller, service, host, exclude, *, version_only: bool):
    if exclude is not None:
        try:
            if len(workspace_parts(exclude)) != 1:
                raise ValueError("not a top-level entry")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid archive exclusion") from exc
    directory = await access.current_run_workspace(
        service, tenant_id=caller.tenant_id, agent_id=caller.agent_id,
        thread_id=thread_id, run_id=run_id,
    )
    storage = host.workspace_storage
    if storage is None:
        operation = workspace_version if version_only else prepare_download
        args = (host.paths.workspace_path(caller.tenant_id, caller.agent_id), directory)
    else:
        operation = getattr(storage, "workspace_version", None) if version_only else storage.prepare_download
        if operation is None:
            raise HTTPException(501, "workspace content versions are not supported")
        args = (caller.tenant_id, caller.agent_id, directory)

    max_bytes = host.settings.run_export_max_bytes
    try:
        result = await file_operation(
            operation, *args, max_bytes=max_bytes, max_entries=_RUN_EXPORT_MAX_ENTRIES,
            exclude_root_entry=exclude,
        )
    except HTTPException as exc:
        if exc.status_code != 413:
            raise
        if isinstance(exc.__cause__, ArchiveBytesExceeded):
            code = "run.export_too_large"
            message = f"Run export exceeds {max_bytes} uncompressed bytes"
        elif isinstance(exc.__cause__, ArchiveEntriesExceeded):
            code = "run.export_too_many_entries"
            message = f"Run export exceeds {_RUN_EXPORT_MAX_ENTRIES} entries"
        else:
            raise
        body = error_payload(status_code=413, message=message, detail=code)
        body["data"] = {"max_bytes": max_bytes, "max_entries": _RUN_EXPORT_MAX_ENTRIES}
        return JSONResponse(status_code=413, content=body)

    try:
        # Admission may advance during either hashing or ZIP creation.
        await access.current_run_workspace(
            service, tenant_id=caller.tenant_id, agent_id=caller.agent_id,
            thread_id=thread_id, run_id=run_id, expected_directory=directory,
        )
    except BaseException:
        if not version_only:
            result[0].close()
        raise
    return success(result) if version_only else download_response(result)


@external_router.get("/runs/{thread_id}/{run_id}/files/version")
async def get_run_files_version(thread_id: str, run_id: str, caller: CallerDep,
                                service: ConversationDep, host: HostDep,
                                exclude: str | None = Query(default=None, max_length=255)):
    return await _run_files(thread_id, run_id, caller, service, host, exclude, version_only=True)


@external_router.get("/runs/{thread_id}/{run_id}/files")
async def download_run_files(thread_id: str, run_id: str, caller: CallerDep,
                             service: ConversationDep, host: HostDep,
                             exclude: str | None = Query(default=None, max_length=255)):
    return await _run_files(thread_id, run_id, caller, service, host, exclude, version_only=False)


router = APIRouter()
router.include_router(agent_router)
router.include_router(thread_router)
router.include_router(approval_router)
router.include_router(download_router)
router.include_router(external_router)
