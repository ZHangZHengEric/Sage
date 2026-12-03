"""Exercise both workspace fences against a cold Redis/MySQL reader and a live writer."""
import asyncio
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


@pytest.mark.parametrize("mysql_stores", [("mysql", "live")], indirect=True)
async def test_large_admissions_and_concurrent_file_polls(tmp_path, mysql_stores, monkeypatch):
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
                    "server_v2.external.workspace_path": "site", "large_command": "x" * (2 << 20),
                }),
            )
            return (await writer.create_run(command, context)).handle

        for turn in range(6):
            run = await admit(turn)
        await writer._archive_session(sid)
        base = f"/api/agents/{agent}/runs/{sid}/5/files"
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
