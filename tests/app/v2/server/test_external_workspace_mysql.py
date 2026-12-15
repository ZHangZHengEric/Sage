"""Exercise both workspace fences against a cold Redis/MySQL reader and a live writer."""
import asyncio
from contextlib import asynccontextmanager
from copy import copy
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient

from app.v2.server.conversations.agui.service import _external_run_key
from app.v2.server.conversations.bindings import SessionBinding
from app.v2.server.main import create_app
from app.v2.server.routers.deps import get_conversations
from sagents.v2.contracts.commands import RunConfig, StartRun
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode
from sagents.v2.runtime.session.access import AuthorizedSessionAccess
from tests.app.v2.server.test_external_chat import make_host, setup_agent
from tests.sagents.v2 import test_distributed_redis_mysql_session_store as distributed


mysql_stores = distributed.stores


@asynccontextmanager
async def workspace_client(tmp_path, mysql_stores, *, command_size=0):
    writer, reader = mysql_stores
    writer.archive_batch_rows = 1
    sid = "project"
    with TestClient(create_app(make_host(tmp_path))) as setup:
        setup_agent(setup)
        agent = setup.headers["SAGE-AGENT-ID"]
        headers = {**setup.headers, "SAGE-TENANT-ID": "tenant-a"}

    host = make_host(tmp_path)
    app = create_app(host)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers,
    ) as client:
        service = copy(host.conversations)
        service.session_access = AuthorizedSessionAccess(reader)
        app.dependency_overrides[get_conversations] = lambda: service
        owner = await service.runs.catalog.agent_owner(agent)
        context = service.context_for(owner)
        await service.threads.bind(SessionBinding(sid, owner, "tenant-a", agent))
        root = host.paths.workspace_path("tenant-a", agent) / "site"
        root.mkdir(parents=True)
        (root / "index.txt").write_bytes(b"project bytes")

        async def admit(turn):
            command = StartRun(
                session_id=sid, agent_id=agent, input=(), resolved_spec_hash="sha256:fixture",
                session_concurrency_mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
                idempotency_key=_external_run_key(sid, str(turn)),
                config=RunConfig(metadata={
                    "server_v2.workspace_user_id": "tenant-a", "server_v2.external.run_id": str(turn),
                    "server_v2.external.workspace_path": "site", "large_command": "x" * command_size,
                }),
            )
            return (await writer.create_run(command, context)).handle

        yield client, f"/api/agents/{agent}/runs/{sid}", context, admit


@pytest.mark.parametrize("mysql_stores", [("mysql", "live")], indirect=True)
async def test_large_admissions_and_concurrent_file_polls(tmp_path, mysql_stores, monkeypatch):
    writer, reader = mysql_stores
    sid = "project"
    async with workspace_client(tmp_path, mysql_stores, command_size=2 << 20) as (client, runs, context, admit):
        for turn in range(6):
            run = await admit(turn)
        await writer._archive_session(sid)
        base = runs + "/5/files"
        files, version = await asyncio.gather(client.get(base), client.get(base + "/version"))
        assert files.status_code == version.status_code == 200
        with ZipFile(BytesIO(files.content)) as archive:
            assert archive.read("site/index.txt") == b"project bytes"
        assert version.json()["data"]["bytes"] == len(b"project bytes")
        assert sid not in reader._loaded_session_ids

        # Freeze both polls after MySQL has selected the old Run. Commit and
        # admit a newer Run before either poll is allowed to return that result.
        original = reader._archive.latest_authorized_session_command
        pending, release = asyncio.Event(), asyncio.Event()
        reads = 0

        async def delay_result(*args):
            nonlocal reads
            command = await original(*args)
            reads += 1
            if reads == 2:
                pending.set()
            await release.wait()
            return command

        monkeypatch.setattr(reader._archive, "latest_authorized_session_command", delay_result)
        polls = asyncio.gather(client.get(base), client.get(base + "/version"))
        try:
            await asyncio.wait_for(pending.wait(), 30)
            writer.coordination_wait_seconds = 0.25
            running = await writer.commit_run(
                run_id=run.run_id, expected_revision=run.run_revision,
                expected_states={RunState.QUEUED}, new_state=RunState.RUNNING,
                drafts=(), context=context, idempotency_key="running",
            )
            await writer.commit_run(
                run_id=run.run_id, expected_revision=running.run.revision,
                expected_states={RunState.RUNNING}, new_state=RunState.COMPLETED,
                drafts=(), context=context, idempotency_key="completed",
            )
            await admit(6)
        finally:
            release.set()
            responses = await polls
        assert (await writer.get_run(run.run_id)).state == RunState.COMPLETED
        for response in responses:
            assert response.status_code == 409
            assert response.json()["error_detail"] == "stale_workspace"


@pytest.mark.parametrize("mysql_stores", [("mysql", "fake"), ("mysql", "live")], indirect=True)
@pytest.mark.parametrize(("replace_run", "inject_conflict"), [(False, False), (False, True), (True, True)])
@pytest.mark.timeout(30)
async def test_completed_download_crosses_archive_ack(tmp_path, mysql_stores, monkeypatch, replace_run, inject_conflict):
    from app.v2.server.observability.context import get_request_id
    from sagents.v2.contracts.errors import ConflictError, ErrorCategory, RuntimeErrorInfo

    writer, reader = mysql_stores
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    if isinstance(writer._archive, distributed.Archive):
        monkeypatch.setattr(writer._archive, "_fetch_execution_session_for_install",
                            writer._archive._fetch_session, raising=False)
    async with workspace_client(tmp_path, mysql_stores) as (client, runs, context, admit):
        run = await admit(1)
        revision = run.run_revision
        for before, after in [(RunState.QUEUED, RunState.RUNNING), (RunState.RUNNING, RunState.COMPLETED)]:
            result = await writer.commit_run(
                run_id=run.run_id, expected_revision=revision, expected_states={before},
                new_state=after, drafts=(), context=context, idempotency_key=after.value,
            )
            revision = result.run.revision
        assert (await writer.get_run(run.run_id)).state == RunState.COMPLETED

        # Pause after capture, outside the mutation guard. All HTTP requests
        # must be in flight when the archive switches the Redis baseline.
        captured, proceed, ready, release = (asyncio.Event() for _ in range(4))
        snapshot = writer._write_archive_snapshot
        latest = reader.latest_authorized_session_command
        requests = {"zip": "", "zip2": "", "version": "/version"}
        calls = {}
        fence = 2 if replace_run else 1

        async def pause_snapshot(*args):
            captured.set()
            await proceed.wait()
            await snapshot(*args)

        async def race(*args):
            command = await latest(*args)
            request = get_request_id()
            calls[request] = calls.get(request, 0) + 1
            if calls[request] == fence:
                if sum(count == fence for count in calls.values()) == len(requests):
                    ready.set()
                await release.wait()
                if not inject_conflict:
                    return command
                # Force the transient read failure deterministically. The
                # archive, admission, re-read and both HTTP fences are real.
                raise ConflictError(RuntimeErrorInfo(
                    code="session.revision_conflict", category=ErrorCategory.CONFLICT,
                    message="Session changed during history read",
                ))
            return command

        monkeypatch.setattr(writer, "_write_archive_snapshot", pause_snapshot)
        monkeypatch.setattr(reader, "latest_authorized_session_command", race)
        archive = asyncio.create_task(writer._archive_session(run.session_id))
        await asyncio.wait_for(captured.wait(), 5)
        polls = asyncio.gather(*(
            client.get(runs + "/1/files" + suffix, headers={"X-Request-ID": name})
            for name, suffix in requests.items()
        ))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            proceed.set()
            await archive
            assert await writer._redis.hget(writer._session_key(run.session_id), "base_archive")
            if replace_run:
                await admit(2)
        finally:
            proceed.set()
            release.set()
            await archive
            files, second, version = await polls
        assert calls == dict.fromkeys(requests, 3 if inject_conflict else 2)
        if replace_run:
            for response in (files, second, version):
                assert response.status_code == 409
                assert response.json()["error_detail"] == "stale_workspace"
                assert b"project bytes" not in response.content
        else:
            assert files.status_code == second.status_code == version.status_code == 200
            for response in (files, second):
                with ZipFile(BytesIO(response.content)) as downloaded:
                    assert downloaded.read("site/index.txt") == b"project bytes"
            assert version.json()["data"]["bytes"] == len(b"project bytes")
