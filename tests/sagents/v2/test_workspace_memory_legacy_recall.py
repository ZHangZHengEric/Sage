"""Workspace search extends the original memory search without replacing it."""

import asyncio

import pytest

from sagents.v2.context import ContextProjection
from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.items import TextBlock
from sagents.v2.memory import MemoryRecord, MemoryService
from sagents.v2.memory.plugins.filesystem_bm25 import FilesystemBm25MemoryProvider
from sagents.v2.model import ModelMessage
from sagents.v2.session_memory import SessionMemoryService, SqliteBm25SessionMemoryProvider
from sagents.v2.testing.runtime import ephemeral_runtime
from sagents.v2.tool import ToolCall, ToolInvocation
from sagents.v2.tool.official.memory import MemoryTools
from tests.sagents.v2.test_official_tool_provider_matrix import CONTEXT, plugin_for


@pytest.mark.parametrize("scope_mode", ["principal", "agent", "session"])
@pytest.mark.parametrize("top_k", [1, 3, 100])
async def test_workspace_search_preserves_legacy_queries_and_result_groups(tmp_path, scope_mode, top_k):
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "release.md").write_text("cobaltcoffee workspace decision")
    runtime = ephemeral_runtime()
    run = await runtime.start_run(StartRun(
        agent_id="agent_1", session_id="session_1", resolved_spec_hash="sha256:test",
        input=(InputItem(role="user", content=(TextBlock(text="current"),)),),
        idempotency_key="legacy-memory",
    ), CONTEXT)
    provider = FilesystemBm25MemoryProvider(tmp_path / "memory")
    memory = MemoryService(provider, session_store=runtime.session_store, scope_mode=scope_mode)
    scope = await memory.scope_for_run(run.run_id, CONTEXT)
    for memory_id, owner, content in (
        ("first", scope, "cobaltcoffee saved preference"),
        ("second", scope, "cobaltcoffee remembered release process"),
        ("foreign-user", scope.model_copy(update={"principal_id": "another-user"}), "cobaltcoffee foreign secret"),
        ("foreign-workspace", scope.model_copy(update={"workspace_id": "another-workspace"}), "cobaltcoffee foreign workspace"),
    ):
        await provider.remember(MemoryRecord(memory_id=memory_id, scope=owner, content=content,
            kind="preference", metadata={"confirmed": True}, source={"run_id": "previous-run"},
            created_at=utc_now(), updated_at=utc_now()))
    history = SessionMemoryService(SqliteBm25SessionMemoryProvider(tmp_path / "history"))
    omitted = ModelMessage(role="user", content=(TextBlock(text="cobaltcoffee previous discussion"),),
                           metadata={"source_item_id": "omitted"})
    visible = ModelMessage(role="user", content=(TextBlock(text="cobaltcoffee current question"),),
                           metadata={"source_item_id": "visible"})
    await history.observe_projection(run.run_id, ContextProjection(
        messages=(visible,), historical_messages=(omitted,), source_message_count=2,
    ), session_id=run.session_id, source_messages=(omitted, visible))
    official = await plugin_for(root, run_id=run.run_id)
    official.runtime.memory_service = memory
    official.runtime.session_memory_service = history
    plugin = WorkspaceMemoryToolPlugin(official.runtime)
    call = ToolCall(tool_name="search_memory", arguments={"query": "cobaltcoffee", "top_k": top_k},
        tool_call_id="search", operation_id="search", idempotency_key="search",
        owner_run_id=run.run_id, owner_session_id=run.session_id, owner_agent_id="agent_1")
    try:
        await asyncio.wait_for(plugin.tools.index.worker.ready.wait(), 5)
        legacy = await MemoryTools(official.runtime).search_memory(
            "cobaltcoffee", top_k=top_k, invocation=ToolInvocation(call, CONTEXT))
        actual = (await plugin.executor.execute(call, CONTEXT)).content[0].value
        for key in ("status", "query", "long_term_results", "session_results"):
            assert actual[key] == legacy[key]
        assert {hit["memory_id"] for hit in actual["long_term_results"]} <= {"first", "second"}
        assert actual["long_term_results"]
        assert [hit["memory_id"] for hit in actual["session_results"]] == ["omitted"]
        retained = [hit for hit in actual["results"] if hit["memory_type"] != "workspace"]
        assert retained == legacy["results"][:len(retained)]
        assert len(actual["results"]) <= top_k
        assert actual["workspace_results"][0]["path"].endswith("release.md")
        if top_k == 100:
            assert len(actual["results"]) == len(legacy["results"]) + 1
        (root / "release.md").unlink()
        without_files = (await plugin.executor.execute(call.model_copy(update={
            "idempotency_key": "no-files", "tool_call_id": "no-files", "operation_id": "no-files",
        }), CONTEXT)).content[0].value
        for key, value in legacy.items():
            assert without_files[key] == value
        assert without_files["workspace_results"] == []
    finally:
        await plugin.close()


async def test_workspace_search_does_not_add_a_legacy_query_length_limit(tmp_path):
    from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin

    (tmp_path / "release.md").write_text("cobaltcoffee decision")
    plugin = WorkspaceMemoryToolPlugin((await plugin_for(tmp_path)).runtime)
    query = "cobaltcoffee " * 400
    call = ToolCall(tool_name="search_memory", arguments={"query": query},
        tool_call_id="long-query", operation_id="long-query", idempotency_key="long-query",
        owner_run_id="run_1", owner_session_id="session_1", owner_agent_id="agent_1")
    try:
        await asyncio.wait_for(plugin.tools.index.worker.ready.wait(), 5)
        legacy = await MemoryTools(plugin.runtime).search_memory(query, invocation=ToolInvocation(call, CONTEXT))
        actual = (await plugin.executor.execute(call, CONTEXT)).content[0].value
        assert actual["long_term_results"] == legacy["long_term_results"] == []
        assert actual["session_results"] == legacy["session_results"] == []
        assert actual["workspace_results"]
    finally:
        await plugin.close()
