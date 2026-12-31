import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryConfig, WorkspaceMemoryToolPlugin
from sagents.v2.memory.plugins.workspace_memory.store import Store, prepare
from sagents.v2.runtime.execution.sandbox import FileOperation
from sagents.v2.runtime.execution.sandbox.contracts import FileScanEntry
from sagents.v2.tool import ToolInvocation
from tests.sagents.v2.test_official_tool_provider_matrix import CONTEXT, plugin_for
from tests.sagents.v2.test_workspace_memory_plugin import eventually, search, workspace_plugin
from tests.sagents.v2.test_workspace_memory_scan import invocation


async def test_cold_search_never_waits_for_index_and_restart_drains_pending(tmp_path, monkeypatch):
    path = tmp_path / "notes.md"
    path.write_text("coldkeyword")
    runtime = (await plugin_for(tmp_path)).runtime
    blocked = asyncio.Event()

    async def stalled(*args, **kwargs):
        blocked.set()
        await asyncio.Event().wait()

    async def scope(*args):
        from sagents.v2.memory import MemoryScope
        return MemoryScope(principal_id="test")

    async def recall(*args, **kwargs):
        record = SimpleNamespace(content="old", session_id="session_1", role="user", record_id="item", memory_id="old", kind="fact", source={}, metadata={}, position=1)
        return [SimpleNamespace(record=record, score=1, reason="bm25")]

    monkeypatch.setattr(runtime.sandbox.filesystem, "read_bytes", stalled)
    runtime.session_memory_service = SimpleNamespace(recall=recall)
    runtime.memory_service = SimpleNamespace(scope_for_run=scope, recall=recall)
    plugin = WorkspaceMemoryToolPlugin(runtime)
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        result = await asyncio.wait_for(search(plugin, "coldkeyword"), .5)
        assert result["long_term_results"] and result["session_results"]
        assert result["workspace_scan"]["status"] == "building"
        assert not result["workspace_results"]
        store = plugin.tools.index.worker.store
        assert store.pending()
    finally:
        await plugin.close()

    resumed = await workspace_plugin(tmp_path)
    try:
        assert resumed.tools.index.worker.store.path == store.path
        assert not store.pending()
        assert (await search(resumed, "coldkeyword"))["workspace_results"]
    finally:
        await resumed.close()


async def test_debounce_rename_omitted_notifications_and_cached_permissions(tmp_path, monkeypatch):
    plugin = await workspace_plugin(tmp_path)
    index = plugin.tools.index
    fs = plugin.runtime.sandbox.filesystem
    try:
        for i in range(10):
            await plugin.runtime.write_text("burst.md", f"burstword{i}", invocation())
        await eventually(plugin, "burstword9")
        assert index.worker.reads == 1
        assert not (await search(plugin, "burstword0"))["workspace_results"]
        before = index.worker.scans, index.worker.reads

        def unexpected(*args, **kwargs):
            pytest.fail("search attempted a directory scan or file read")

        with monkeypatch.context() as patch:
            patch.setattr(fs, "scan_paths", unexpected)
            patch.setattr(fs, "read_bytes", unexpected)
            patch.setattr(fs, "stat", unexpected)
            for i in range(10):
                assert (await search(plugin, "burstword9", f"repeat{i}"))["workspace_results"]
            authorize = fs.authorize_index

            def restricted(path, operation, **kwargs):
                if path.endswith("burst.md") and operation == FileOperation.READ:
                    raise PermissionError("revoked")
                return authorize(path, operation, **kwargs)

            patch.setattr(fs, "authorize_index", restricted)
            assert not (await search(plugin, "burstword9", "revoked"))["workspace_results"]
        assert (index.worker.scans, index.worker.reads) == before
        other = CONTEXT.model_copy(update={"actor": CONTEXT.actor.model_copy(update={"tenant_id": "other"})})
        with pytest.raises(SageV2Error, match="another tenant"):
            await index.search("burstword9", 5, ToolInvocation(invocation().call, other))
        # Simulate one dropped watcher batch, then run the periodic reconciliation.
        index._watcher.cancel()
        await asyncio.gather(index._watcher, return_exceptions=True)
        (tmp_path / "burst.md").rename(tmp_path / "renamed.md")
        assert not (await search(plugin, "burstword9", "stale"))["workspace_results"]
        index.worker.changed()
        hit = (await eventually(plugin, "burstword9"))["workspace_results"][0]
        assert Path(hit["path"]).name == "renamed.md"
        await plugin.runtime.delete_file("renamed.md", invocation())
        async with asyncio.timeout(2):
            while index.worker.store.search("burstword9", 1)[0]:
                await asyncio.sleep(.02)
    finally:
        await plugin.close()


def test_stale_scan_and_late_write_cannot_overwrite_newer_version(tmp_path):
    old, new = Store(tmp_path / "index.db"), Store(tmp_path / "index.db")
    old.initialize()
    config = WorkspaceMemoryConfig()
    path = "doc.md"

    def update(store, revision):
        epoch, _ = store.snapshot()
        entry = FileScanEntry(path=path, size=8, version=revision)
        assert store.plan(epoch, {path: entry}, config, full=False)
        return store.pending()[0][0]

    first = update(old, "first")
    stale_epoch, _ = old.snapshot()
    second = update(new, "second")
    new.publish([(second, prepare(path, b"newvalue"))])
    old.publish([(first, prepare(path, b"oldvalue"))])
    assert not old.plan(stale_epoch, {}, config, full=True)
    assert new.search("newvalue", 1)[0] and not new.search("oldvalue", 1)[0]
    late = update(old, "third")
    assert new.plan(new.snapshot()[0], {path: None}, config, full=False)
    old.publish([(late, prepare(path, b"oldvalue"))])
    assert not new.search("oldvalue", 1)[0]


async def test_shell_move_and_delete_are_incremental(tmp_path):
    plugin = await workspace_plugin(tmp_path)
    try:
        worker = plugin.tools.index.worker
        for command, expected in (
            ("printf shellkeyword > before.md", "before.md"),
            ("mv before.md after.md", "after.md"),
        ):
            process = await asyncio.create_subprocess_exec("/bin/sh", "-c", command, cwd=tmp_path)
            assert await process.wait() == 0
            async with asyncio.timeout(2):
                while True:
                    hits, _ = worker.store.search("shellkeyword", 5)
                    if [item[0]["path"] for item in hits] == [expected]:
                        break
                    await asyncio.sleep(.02)
        (tmp_path / "after.md").unlink()
        async with asyncio.timeout(2):
            while worker.store.search("shellkeyword", 5)[0]:
                await asyncio.sleep(.02)
        assert worker.scans == 1
    finally:
        await plugin.close()


async def test_overlapping_runs_share_disk_and_late_reader_cannot_replace_update(tmp_path, monkeypatch):
    doc = tmp_path / "decision.md"
    doc.write_text("oldword")
    runtime = (await plugin_for(tmp_path)).runtime
    original = runtime.sandbox.filesystem.read_bytes
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(path, **kwargs):
        raw = await original(path, **kwargs)
        entered.set()
        await release.wait()
        return raw

    monkeypatch.setattr(runtime.sandbox.filesystem, "read_bytes", delayed)
    slow = WorkspaceMemoryToolPlugin(runtime)
    other = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        doc.write_text("newword")
        other = WorkspaceMemoryToolPlugin((await plugin_for(tmp_path, run_id="run_2")).runtime)
        first, second = slow.tools.index.worker, other.tools.index.worker
        await asyncio.wait_for(second.ready.wait(), 3)
        assert first.store.path == second.store.path
        assert second.store.search("newword", 1)[0]
        release.set()
        await asyncio.wait_for(first.ready.wait(), 3)
        assert (await search(slow, "newword"))["workspace_results"]
        assert not second.store.search("oldword", 1)[0]
    finally:
        release.set()
        await slow.close()
        if other:
            await other.close()
