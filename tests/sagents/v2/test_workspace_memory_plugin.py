"""Workspace memory uses real sandbox I/O and the existing history boundary."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from sagents.v2.context import ContextProjection
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.items import TextBlock
from sagents.v2.model import ModelMessage
from sagents.v2.runtime.extensions.official import builtin_extension_registry
from sagents.v2.session_memory import (
    SessionMemoryService,
    SqliteBm25SessionMemoryProvider,
)
from sagents.v2.tool import ToolCall
from tests.sagents.v2.test_official_tool_provider_matrix import CONTEXT, plugin_for


async def workspace_plugin(root, **config):
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin

    official = await plugin_for(root)
    plugin = WorkspaceMemoryToolPlugin(official.runtime, **config)
    await asyncio.wait_for(plugin.tools.index.worker.ready.wait(), 5)
    return plugin


async def eventually(plugin, query, *, count=1, timeout=2):
    async with asyncio.timeout(timeout):
        while True:
            result = await search(plugin, query, key=str(asyncio.get_running_loop().time()))
            if len(result["workspace_results"]) == count:
                return result
            await asyncio.sleep(0.02)


async def search(plugin, query, key="search", **arguments):
    result = await plugin.executor.execute(ToolCall(
        tool_name="search_memory", arguments={"query": query, **arguments},
        tool_call_id=key, operation_id=key, idempotency_key=key,
        owner_run_id="run_1", owner_session_id="session_1", owner_agent_id="agent_1",
    ), CONTEXT)
    return result.content[0].value


async def test_search_combines_files_and_only_omitted_authorized_history(tmp_path):
    root = tmp_path / "workspace"
    (root / "memory").mkdir(parents=True)
    (root / "memory" / "deploy.md").write_text("# 发布\n采用蓝绿发布，先观察再清理。\n")
    plugin = await workspace_plugin(root)
    history = SessionMemoryService(SqliteBm25SessionMemoryProvider(tmp_path / "history"))
    plugin.runtime.session_memory_service = history
    old = ModelMessage(role="user", content=(TextBlock(text="蓝绿发布的历史决定"),),
                       metadata={"source_item_id": "old"})
    visible = ModelMessage(role="user", content=(TextBlock(text="蓝绿发布当前问题"),),
                           metadata={"source_item_id": "visible"})
    await history.observe_projection("run_1", ContextProjection(
        messages=(visible,), historical_messages=(old,), source_message_count=2,
    ), session_id="session_1", source_messages=(old, visible))
    try:
        result = await search(plugin, "蓝绿发布")
        assert result["status"] == "success"
        hit = result["workspace_results"][0]
        assert hit["path"] == plugin.runtime.virtual_path("memory/deploy.md")
        assert hit["start_line"] == 1 and hit["end_line"] == 2
        assert "先观察" in hit["content"]
        assert [hit["memory_id"] for hit in result["session_results"]] == ["old"]
        assert {hit["memory_type"] for hit in result["results"]} == {"workspace", "session"}
        foreign = await search(plugin, "蓝绿发布", key="foreign", session_id="another-session")
        assert foreign["session_results"] == []
    finally:
        await plugin.close()


async def test_incremental_search_refreshes_edits_deletes_and_filename_matches(tmp_path, monkeypatch):
    (tmp_path / "release.md").write_text("cobaltcoffee original")
    (tmp_path / "notes.txt").write_text("unrelated content")
    plugin = await workspace_plugin(tmp_path)
    reads = []
    original = plugin.runtime.sandbox.filesystem.read_bytes

    async def counted(path, **kwargs):
        reads.append(path)
        return await original(path, **kwargs)

    monkeypatch.setattr(plugin.runtime.sandbox.filesystem, "read_bytes", counted)
    try:
        assert (await search(plugin, "cobaltcoffee"))["workspace_results"]
        cold_reads = len(reads)
        assert (await search(plugin, "release", "filename"))["workspace_results"][0]["path"].endswith("release.md")
        assert len(reads) == cold_reads
        (tmp_path / "release.md").write_text("changedcoffee replacement")
        assert not (await search(plugin, "cobaltcoffee", "old"))["workspace_results"]
        await eventually(plugin, "changedcoffee")
        assert len(reads) == cold_reads + 1
        (tmp_path / "release.md").unlink()
        assert not (await search(plugin, "changedcoffee", "deleted"))["workspace_results"]
    finally:
        await plugin.close()


async def test_search_skips_dependencies_binary_large_and_linked_files(tmp_path):
    (tmp_path / "memory.md").write_text("cobaltcoffee public")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "huge.md").write_bytes(b"cobaltcoffee" * 10000)
    (tmp_path / ".env").write_text("cobaltcoffee secret")
    (tmp_path / "binary.md").write_bytes(b"cobaltcoffee\x00\xff")
    (tmp_path / "large.md").write_bytes(b"cobaltcoffee" * 100)
    (tmp_path / "link.md").symlink_to(tmp_path / ".env")
    plugin = await workspace_plugin(tmp_path, max_file_bytes=128)
    try:
        result = await search(plugin, "cobaltcoffee")
        assert [hit["path"] for hit in result["workspace_results"]] == [plugin.runtime.virtual_path("memory.md")]
        assert result["workspace_scan"]["skipped_files"] == 2
    finally:
        await plugin.close()


@pytest.mark.parametrize("config", [{"max_entries": 1}, {"max_files": 1}, {"max_total_bytes": 10}])
async def test_workspace_quota_failure_is_explicit(tmp_path, config):
    (tmp_path / "one.md").write_text("cobaltcoffee one")
    (tmp_path / "two.md").write_text("cobaltcoffee two")
    plugin = await workspace_plugin(tmp_path, **config)
    try:
        result = await search(plugin, "cobaltcoffee")
        assert result["workspace_scan"]["status"] == "over_quota"
        assert not result["workspace_results"]
    finally:
        await plugin.close()


async def test_plugin_isolated_to_run_sandbox_and_read_permissions(tmp_path):
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin
    from sagents.v2.runtime.execution.sandbox import FileOperation, FileSystemPolicy

    (tmp_path / "private.md").write_text("cobaltcoffee private")
    official = await plugin_for(tmp_path, filesystem=FileSystemPolicy(
        allowed_operations=frozenset({FileOperation.LIST}),
    ))
    plugin = WorkspaceMemoryToolPlugin(official.runtime)
    try:
        with pytest.raises(SageV2Error, match="not allowed"):
            await search(plugin, "cobaltcoffee")
    finally:
        await plugin.close()
    other = tmp_path / "other"
    other.mkdir()
    isolated = await workspace_plugin(other)
    try:
        assert not (await search(isolated, "cobaltcoffee"))["results"]
    finally:
        await isolated.close()


async def test_plugin_registration_preserves_other_official_tools(tmp_path):
    registry = builtin_extension_registry()
    registration = registry.get("sage.tool.workspace-memory")
    runtime = (await plugin_for(tmp_path)).runtime
    plugin = registration.factory(SimpleNamespace(config={}), SimpleNamespace(require=lambda _: runtime))
    try:
        tools = await plugin.catalog.list_tools(run_id="run_1")
        names = [tool.name for tool in tools]
        assert names.count("search_memory") == 1
        assert {"file_read", "grep", "todo_read"} <= set(names)
        result = await search(plugin, "missing")
        assert result["results"] == []
        assert "workspace" in next(tool.description for tool in tools if tool.name == "search_memory").lower()
    finally:
        await plugin.close()


async def test_registered_plugin_is_used_by_sdk_automatic_recall(tmp_path):
    from sagents.v2.contracts.commands import InputItem, StartRun
    from sagents.v2.contracts.events import ItemEventData
    from sagents.v2.contracts.items import ToolResultItemData
    from sagents.v2.model.contracts import (
        ModelEventKind,
        ModelResponse,
        ModelStreamEvent,
    )
    from sagents.v2.package.manifest.runtime import CapabilitySelection
    from sagents.v2.package.presets import BuiltinPackageFactory
    from sagents.v2.testing.plugins.scripted_model import (
        ScriptedModelProvider,
        ScriptedModelStep,
    )
    from tests.sagents.v2.model_fixture import TEST_MODELS
    from tests.sagents.v2.sdk_fixture import build_registered_package

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "memory.md").write_text("cobaltcoffee deployment decision")
    package = BuiltinPackageFactory.create("assistant", package_id="workspace.memory")
    name = package.entrypoint.agent
    agent = package.agents[name]
    package = package.model_copy(update={
        "agents": {name: agent.model_copy(update={"tools": ("search_memory", "file_read"),
            "memory": agent.memory.model_copy(update={"recall": True, "auto_write": False})})},
        "runtime": package.runtime.model_copy(update={"capabilities": {
            **package.runtime.capabilities,
            "execution.binding": CapabilitySelection(plugin="sage.execution.binding.local-workspace",
                config={"workspace": str(root), "policy": {"process": {"enabled": False}}}),
            "tool.provider": CapabilitySelection(plugin="sage.tool.workspace-memory"),
            "memory.provider": CapabilitySelection(plugin="sage.memory.noop"),
            "memory.recall-query": CapabilitySelection(plugin="sage.memory.recall-query.direct"),
            "tool.selection-policy": CapabilitySelection(plugin="sage.tool-selection.direct"),
            "agent.continuation-policy": CapabilitySelection(plugin="sage.agent.continuation.deterministic"),
        }}),
    })
    model = ScriptedModelProvider((ScriptedModelStep(events=(ModelStreamEvent(
        kind=ModelEventKind.COMPLETED, response=ModelResponse(response_id="done", text="ok", finish_reason="stop"),
    ),)),))
    application = await build_registered_package(tmp_path / "app", package=package, models=TEST_MODELS, model=model)
    try:
        loaded = application.loaded_agents[0]
        stream = await application.entrypoint().run_stream(StartRun(agent_id=loaded.id,
            resolved_spec_hash=loaded.composition_hash, idempotency_key="recall",
            input=(InputItem(role="user", content=(TextBlock(text="cobaltcoffee"),)),)), CONTEXT, agent=loaded)
        run = await stream.wait()
        assert run.state.value == "completed"
        assert [tool.name for tool in model.requests[0].tools].count("search_memory") == 1
        events = await application.service("session.access").read_events(run.run_id, CONTEXT)
        outputs = [block.value for event in events
                   if isinstance(event.data, ItemEventData) and event.data.item is not None
                   and isinstance(event.data.item.data, ToolResultItemData)
                   for block in event.data.item.data.content if hasattr(block, "value")]
        assert any(result.get("workspace_results", [{}])[0].get("path", "").endswith("memory.md")
                   for result in outputs)
    finally:
        await application.close()


async def test_search_preserves_line_numbers_and_finds_empty_files_by_name(tmp_path):
    (tmp_path / "emptyrelease.md").write_text("")
    (tmp_path / "details.md").write_text("unrelated\n" * 45 + "cobaltcoffee decision\n")
    (tmp_path / "long.md").write_text("prefix " * 1000 + "cobaltcoffee tail")
    plugin = await workspace_plugin(tmp_path)
    try:
        empty = await search(plugin, "emptyrelease")
        assert empty["workspace_results"][0]["path"].endswith("emptyrelease.md")
        result = await search(plugin, "cobaltcoffee", "lines")
        details = next(hit for hit in result["workspace_results"] if hit["path"].endswith("details.md"))
        assert details["start_line"] <= 46 <= details["end_line"]
        assert "cobaltcoffee decision" in details["content"]
        long = next(hit for hit in result["workspace_results"] if hit["path"].endswith("long.md"))
        assert long["start_line"] == long["end_line"] == 1
        assert len(long["content"]) <= 2000
        assert "cobaltcoffee tail" in long["content"]
    finally:
        await plugin.close()


async def test_failed_refresh_recovers_without_retaining_deleted_content(tmp_path, monkeypatch):
    (tmp_path / "first.md").write_text("cobaltcoffee first")
    (tmp_path / "second.md").write_text("cobaltcoffee second")
    plugin = await workspace_plugin(tmp_path)
    try:
        assert len((await search(plugin, "cobaltcoffee"))["workspace_results"]) == 2
        (tmp_path / "first.md").write_text("replacementcoffee first")
        (tmp_path / "second.md").write_text("replacementcoffee second")
        original = plugin.runtime.sandbox.filesystem.read_bytes

        async def missing(path, **kwargs):
            if path.endswith("second.md"):
                raise FileNotFoundError(path)
            return await original(path, **kwargs)

        monkeypatch.setattr(plugin.runtime.sandbox.filesystem, "read_bytes", missing)
        await eventually(plugin, "replacementcoffee")
        (tmp_path / "second.md").unlink()
        monkeypatch.setattr(plugin.runtime.sandbox.filesystem, "read_bytes", original)
        assert not (await search(plugin, "cobaltcoffee", "removed"))["workspace_results"]
        assert len((await search(plugin, "replacementcoffee", "recovered"))["workspace_results"]) == 1
    finally:
        await plugin.close()


async def test_run_release_frees_index_and_rejects_later_searches(tmp_path):
    (tmp_path / "notes.md").write_text("cobaltcoffee")
    plugin = await workspace_plugin(tmp_path)
    try:
        await search(plugin, "cobaltcoffee")
        await plugin.executor.release_run("run_1")
        assert plugin.tools.index.worker.task.done()
        assert plugin.tools.index.worker.store.path.exists()
        with pytest.raises(RuntimeError, match="closed"):
            await search(plugin, "cobaltcoffee", "after-release")
    finally:
        await plugin.close()


async def test_cancelled_search_does_not_retain_deleted_content(tmp_path, monkeypatch):
    path = tmp_path / "notes.md"
    path.write_text("cobaltcoffee")
    plugin = await workspace_plugin(tmp_path)
    started, release = threading.Event(), threading.Event()
    original = plugin.tools.index.worker.store.search

    def blocked(*args):
        started.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(plugin.tools.index.worker.store, "search", blocked)
    pending = asyncio.create_task(search(plugin, "cobaltcoffee"))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        path.unlink()
        next_search = asyncio.create_task(search(plugin, "cobaltcoffee", "after-cancel"))
        release.set()
        result = await next_search
        assert result["workspace_scan"]["indexed_files"] <= 1
        assert result["workspace_results"] == []
    finally:
        release.set()
        await plugin.close()
