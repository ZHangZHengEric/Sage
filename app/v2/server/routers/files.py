"""Authenticated workspace browsing, downloads and deletion."""
from __future__ import annotations

import asyncio
import errno
from functools import partial
from urllib.parse import quote

from anyio.to_thread import run_sync
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from app.v2.server.routers.deps import HostDep, ReadUser, CurrentUser, ConversationDep
from app.v2.server.routers.render import error_response, success
from app.v2.server.conversations.cleanup import finish_file_operation, require_idle, reject_local_workspace_drive
from app.v2.server.storage.downloads import SnapshotChangedError, list_directory, prepare_download
from app.v2.server.storage.external_workspaces import delete_workspace_path, workspace_parts

router = APIRouter(tags=["files"])


async def file_operation(function, *args, wait_for_worker=False, **kwargs):
    try:
        run = run_sync if wait_for_worker else asyncio.to_thread
        return await run(partial(function, *args, **kwargs))
    except SnapshotChangedError as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, RecursionError) as exc:
        raise HTTPException(404, "file or directory not found") from exc
    except OverflowError as exc:
        raise HTTPException(413, str(exc)) from exc


def download_response(prepared, *, media_type="application/octet-stream", cache_control="no-store"):
    stream, filename = prepared
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(0)

    def chunks():
        try:
            while chunk := stream.read(1024 * 1024):
                yield chunk
        finally:
            stream.close()

    return StreamingResponse(
        chunks(), media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
                 "Content-Length": str(size), "Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
        background=BackgroundTask(stream.close),
    )


async def workspace_identity(host, caller, read_user, thread_id, agent_id, *, writable=False):
    owner_id = read_user.user_id
    if thread_id:
        record = await host.threads.find(thread_id)
        if record is None or (caller.role != "admin" and record.user_id != caller.user_id):
            raise HTTPException(404, "thread not found")
        if writable and record.user_id != caller.user_id:
            raise HTTPException(403, "admin data viewing is read-only")
        owner_id = record.user_id
        context = host.conversations.context_for(owner_id)
        access = host.conversations.session_access
        command = await access.latest_session_start_command(thread_id, context)
        if command is not None:
            from app.v2.server.storage.workspaces import workspace_user, with_workspace_binding, workspace_agent_id
            command = await with_workspace_binding(command, owner_id, host.threads)
            owner_id = workspace_user(command, owner_id)
            agent_id = workspace_agent_id(command)
        else:
            agent_id = record.agent_id
    elif agent_id:
        catalog = await host.catalog.get(owner_id)
        if not any(agent.id == agent_id for agent in catalog.agents):
            raise HTTPException(404, "agent not found")
    if not agent_id:
        raise HTTPException(400, "agent_id or thread_id is required")
    return owner_id, agent_id


async def workspace_root(host, caller, read_user, thread_id, agent_id):
    owner_id, agent_id = await workspace_identity(host, caller, read_user, thread_id, agent_id)
    return host.paths.workspace_path(owner_id, agent_id)


@router.get("/api/workspace/files")
async def workspace_files(user: ReadUser, caller: CurrentUser, host: HostDep,
                          path: str = Query(default="", max_length=4096),
                          thread_id: str | None = Query(default=None, min_length=1, max_length=256),
                          agent_id: str | None = Query(default=None, min_length=1, max_length=256)):
    if host.workspace_storage is not None:
        owner, selected = await workspace_identity(host, caller, user, thread_id, agent_id)
        return success(await file_operation(host.workspace_storage.list_directory, owner, selected, path))
    root = await workspace_root(host, caller, user, thread_id, agent_id)
    if not root.exists() and not path:
        return success([])
    return success(await file_operation(list_directory, root, path))


@router.get("/api/workspace/download")
async def workspace_download(user: ReadUser, caller: CurrentUser, host: HostDep,
                             path: str = Query(default="", max_length=4096),
                             thread_id: str | None = Query(default=None, min_length=1, max_length=256),
                          agent_id: str | None = Query(default=None, min_length=1, max_length=256)):
    if host.workspace_storage is not None:
        owner, selected = await workspace_identity(host, caller, user, thread_id, agent_id)
        return download_response(await file_operation(host.workspace_storage.prepare_download, owner, selected, path))
    root = await workspace_root(host, caller, user, thread_id, agent_id)
    return download_response(await file_operation(prepare_download, root, path))


@router.delete("/api/workspace/files")
async def workspace_delete(user: CurrentUser, host: HostDep, service: ConversationDep,
                           path: str = Query(min_length=1, max_length=4096),
                           recursive: bool = False,
                           thread_id: str | None = Query(default=None, min_length=1, max_length=256),
                           agent_id: str | None = Query(default=None, min_length=1, max_length=256)):
    try:
        workspace_parts(path)
    except ValueError:
        raise HTTPException(422, "invalid workspace path") from None
    owner_id, agent_id = await workspace_identity(
        host, user, user, thread_id, agent_id, writable=True)
    reject_local_workspace_drive(service, owner_id, agent_id)
    async with service.runs.workspace_guard(owner_id, agent_id):
        await require_idle(service, owner_id, agent_id, owner_id=user.user_id)
        try:
            if host.workspace_storage is not None:
                deleted = await finish_file_operation(host.workspace_storage.delete_path,
                    owner_id, agent_id, path, recursive=recursive)
            else:
                deleted = await finish_file_operation(
                    delete_workspace_path, host.paths, owner_id, agent_id, path, recursive=recursive)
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
    host.workspace_indexes.changed(owner_id, agent_id, [path])
    return success({"path": path, "deleted": deleted})
