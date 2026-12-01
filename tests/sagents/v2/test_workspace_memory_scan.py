"""The search scan is metadata-only, bounded and sandbox-owned."""

import pytest

from sagents.v2.memory.plugins.workspace_memory.index import scan_workspace
from sagents.v2.runtime.execution.sandbox import FileOperation, FileSystemPolicy
from sagents.v2.runtime.execution.sandbox.plugins.cube.files import cube_file_call
from sagents.v2.tool import ToolCall, ToolInvocation
from tests.sagents.v2.test_cube_volume_sandbox import LocalCommandSandbox
from tests.sagents.v2.test_official_tool_provider_matrix import (
    CONTEXT,
    ephemeral_plugin_for,
    plugin_for,
)


def invocation():
    return ToolInvocation(ToolCall(tool_name="search_memory", tool_call_id="scan",
        arguments={}, operation_id="scan", idempotency_key="scan", owner_run_id="run_1"), CONTEXT)


async def test_local_scan_never_reads_file_bodies_and_versions_change(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files

    path = tmp_path / "notes.md"
    path.write_text("first")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "oversize.md").write_bytes(b"x" * 2048)
    (tmp_path / "link.md").symlink_to(path)
    runtime = (await plugin_for(tmp_path)).runtime

    def reject_read(*args):
        pytest.fail("metadata scan read a file body")

    monkeypatch.setattr(files, "read", reject_read)
    root = runtime.virtual_path(None)
    first = await scan_workspace(runtime, root, invocation(), max_entries=100, excluded_dirs=("node_modules",))
    assert len(first) == 1 and first[0].path.endswith("notes.md")
    path.write_text("other")  # same-size edits must invalidate the search cache
    second = await scan_workspace(runtime, root, invocation(), max_entries=100, excluded_dirs=("node_modules",))
    assert first[0].version != second[0].version
    assert set(first[0].model_dump()) == {"path", "size", "version"}
    with pytest.raises(OverflowError):
        await scan_workspace(runtime, root, invocation(), max_entries=1, excluded_dirs=())


async def test_ephemeral_scan_filters_paths_and_retains_change_identity():
    plugin = await ephemeral_plugin_for(FileSystemPolicy(allowed_operations=frozenset(FileOperation)))
    runtime = plugin.runtime
    await runtime.write_text("notes.md", "first", invocation())
    await runtime.write_text("node_modules/ignored.md", "hidden", invocation())
    await runtime.write_text(".private/ignored.md", "private", invocation())
    first = await scan_workspace(runtime, "/workspace", invocation(), max_entries=10, excluded_dirs=("node_modules",))
    assert [item.path for item in first] == ["/workspace/notes.md"]
    await runtime.write_text("notes.md", "other", invocation())
    second = await scan_workspace(runtime, "/workspace", invocation(), max_entries=10, excluded_dirs=("node_modules",))
    assert first[0].version != second[0].version
    with pytest.raises(OverflowError):
        await scan_workspace(runtime, "/workspace", invocation(), max_entries=1, excluded_dirs=())


def test_cube_scan_filters_links_and_dependencies_with_bounded_metadata(tmp_path):
    (tmp_path / "notes.md").write_text("first")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "ignored.md").write_text("ignored")
    (tmp_path / ".env").write_text("secret")
    (tmp_path / "link.md").symlink_to(tmp_path / "notes.md")
    (tmp_path / "invalid\\name.md").write_text("unreadable path")
    sandbox = LocalCommandSandbox()
    options = {"root": str(tmp_path), "max_entries": 10, "excluded_dirs": ["node_modules"]}
    first = cube_file_call(sandbox, "scan", "", **options)
    assert [item["path"] for item in first] == ["notes.md"]
    (tmp_path / "notes.md").write_text("other")
    second = cube_file_call(sandbox, "scan", "", **options)
    assert first[0]["version"] != second[0]["version"]
    with pytest.raises(OverflowError):
        cube_file_call(sandbox, "scan", "", **{**options, "max_entries": 1})


def test_scan_does_not_expand_existing_filesystem_contract():
    from sagents.v2.runtime.execution.sandbox.contracts import FileStat
    from sagents.v2.runtime.execution.sandbox.provider import SandboxFileSystem

    assert "version" not in FileStat.model_fields
    assert not hasattr(SandboxFileSystem, "scan_paths")


async def test_empty_ephemeral_workspace_search():
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin
    from tests.sagents.v2.test_workspace_memory_plugin import search

    official = await ephemeral_plugin_for(FileSystemPolicy(allowed_operations=frozenset(FileOperation)))
    plugin = WorkspaceMemoryToolPlugin(official.runtime)
    try:
        assert (await search(plugin, "missing"))["workspace_results"] == []
    finally:
        await plugin.close()
