"""Observe real Run events across idle HTTP imports and a host restart."""

import asyncio
import base64
import json

import pytest
from fastapi.testclient import TestClient

from app.v2.server.main import create_app
from sagents.v2.contracts.items import JsonBlock, ToolCallItemData, ToolResultItemData
from sagents.v2.agent import observed
from tests.app.v2.server.test_external_chat import make_host, setup_agent
from tests.app.v2.server.test_external_memory_isolation import MemoryTestModel


@pytest.mark.parametrize("sandbox", [{}, {"claw_mode": False, "read_dirs": ["attachments"], "write_dirs": []}])
def test_idle_imports_automatic_recall_and_recovery(tmp_path, monkeypatch, sandbox):
    timings = []
    original = observed.framework_phase_attributes

    def capture(phases):
        result = original(phases)
        values = result.get("framework_phases", {})
        if "memory_recall_query_wall" in values:
            timings.append({k: values[k]["duration_ms"] for k in (
                "memory_recall_query_wall", "workspace_memory_search_wall")})
        return result

    monkeypatch.setattr(observed, "framework_phase_attributes", capture)
    host = make_host(tmp_path, steps=24)
    host.execution.fallback_model = MemoryTestModel(host.execution.fallback_model)
    with TestClient(create_app(host)) as client:
        token = setup_agent(client)
        agent = client.headers["SAGE-AGENT-ID"]
        base = f"/api/agents/{agent}"
        saved = client.put(base, headers={"Authorization": "Bearer " + token},
                           json={"name": "Documents", "sandbox": sandbox, "tools": ["search_memory", "file_read"]})
        assert saved.status_code == 200

        def run(thread, tenant="alice"):
            response = client.post(base + "/runs", headers={"SAGE-TENANT-ID": tenant},
                json={"threadId": thread, "runId": "create",
                      "messages": [{"id": "input", "role": "user", "content": "coffee?"}]})
            assert "RUN_FINISHED" in response.text, response.text

        run("enable")
        root = host.paths.workspace_path("alice", agent)
        worker, = host.workspace_indexes.by_root[root]
        assert worker.task is None or not worker.task.done()
        # The workspace guard has released its lease. No Run owns the upload.
        files = {f"entry-{i}.md": base64.b64encode(f"project{i} decision".encode()).decode() for i in range(128)}
        files["plan.md"] = base64.b64encode(b"notes\ncobaltcoffee decision").decode()
        headers = {"SAGE-TENANT-ID": "alice"}
        response = client.put(base + "/workspace/files", headers=headers,
                              json={"directory": "projects/book", "files": files})
        assert response.status_code == 200, response.text

        async def visible(term, count):
            async with asyncio.timeout(5):
                while True:
                    hits, info = await asyncio.to_thread(worker.store.search, term, 5)
                    if len(hits) == count and info["status"] == "ready":
                        return info
                    await asyncio.sleep(.02)

        assert client.portal.call(visible, "cobaltcoffee", 1)["indexed_files"] >= len(files)
        before = worker.scans, worker.reads
        run("other", "bob")
        run("recall")
        run("repeat")

        async def inspect(thread):
            store = host.application.entrypoint().runtime.session_store
            run_id = (await store.list_session_runs(thread))[0].run_id
            items = [event.data.item.data for event in await store.read_events(run_id)
                     if getattr(event.data, "item", None) is not None]
            call = next(i for i in items if isinstance(i, ToolCallItemData) and i.tool_name == "search_memory")
            result = next(i for i in items if isinstance(i, ToolResultItemData) and i.tool_call_id == call.tool_call_id)
            payload = next(block.value for block in result.content if isinstance(block, JsonBlock))
            return run_id, call.arguments["query"], payload["workspace_results"]

        assert client.portal.call(inspect, "other")[2] == []
        for thread in ("recall", "repeat"):
            run_id, query, hits = client.portal.call(inspect, thread)
            assert query == "cobaltcoffee" and hits[0]["path"].endswith("projects/book/plan.md")
            assert hits[0]["start_line"] == 1 and hits[0]["end_line"] == 2
            print(json.dumps({"run": run_id, "query": query, "hit": hits[0]["path"].split("projects/")[-1],
                              "lines": [1, 2], "extra_scans": worker.scans - before[0],
                              "extra_reads": worker.reads - before[1]}))
        assert (worker.scans, worker.reads) == before
        assert worker.task is None
        assert len(timings) == 4
        print(json.dumps({"scripted_run_phases_ms": timings}))
        response = client.put(base + "/workspace/file", headers=headers, params={"path": "new.md"},
                              content=b"singleupload")
        assert response.status_code == 200, response.text
        client.portal.call(visible, "singleupload", 1)
        response = client.delete(base + "/workspace/files", headers=headers,
                                 params={"path": "projects/book", "recursive": True})
        assert response.status_code == 200
        client.portal.call(visible, "cobaltcoffee", 0)
        path = worker.store.path

    (root / "offline.md").write_text("restartpending")
    restarted = make_host(tmp_path)
    with TestClient(create_app(restarted)) as client:
        async def restored():
            await restarted.workspace_indexes.restore
            worker, = restarted.workspace_indexes.by_root[root]
            await asyncio.wait_for(worker.ready.wait(), 5)
            assert worker.store.path == path and worker.reads == 1
            assert worker.store.search("restartpending", 1)[0]
            assert worker.store.search("singleupload", 1)[0]
            await restarted.workspace_indexes.forget("alice", agent)
            assert not path.exists()
        client.portal.call(restored)


async def test_cube_background_mount_only_for_maintenance(tmp_path):
    from app.v2.server.memory.workspace_indexes import WorkspaceIndexes
    from app.v2.server.storage.paths import prepare_server_v2_storage
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryConfig
    from sagents.v2.runtime.execution.sandbox.plugins.cube import cube_volume_name
    from tests.sagents.v2.cube_fakes import FakeCubeClient

    paths = prepare_server_v2_storage(tmp_path / "host")
    remote = FakeCubeClient(tmp_path / "cube")
    volume = cube_volume_name("user", "agent")
    directory = remote.root / volume
    directory.mkdir(parents=True)
    doc = directory / "notes.md"
    doc.write_text("firstversion")
    manager = WorkspaceIndexes(paths)
    manager.start(remote)
    try:
        await manager.restore
        worker = manager.acquire("test", paths.workspace_path("user", "agent"),
                                 WorkspaceMemoryConfig(), volume=volume)
        await asyncio.wait_for(worker.task, 5)
        assert worker.task is None and worker.store.search("firstversion", 5)[0]
        doc.write_text("otherkeyword")
        manager.changed("user", "agent", ["notes.md"])
        await asyncio.wait_for(worker.task, 5)
        assert not worker.store.search("firstversion", 5)[0]
        assert worker.store.search("otherkeyword", 5)[0]
        assert len(remote.created) == 2 and all(mount.killed for mount in remote.created)
    finally:
        await manager.close()
