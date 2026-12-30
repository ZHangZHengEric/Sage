from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from pydantic import SecretStr

from sagents.v2.contracts.items import JsonBlock
from sagents.v2.contracts.items import TextBlock

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
)
from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.tool import McpServerConfig, McpToolPlugin, ToolCall


CONTEXT = RequestContext(
    actor=ActorRef(principal_id="user_1", principal_type=PrincipalType.USER)
)


class FakeSession:
    def __init__(self) -> None:
        self.calls = []

    async def list_tools(self):
        return {
            "tools": [
                {
                    "name": "search files",
                    "description": "Search remote files",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ]
        }

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return {
            "content": [{"type": "text", "text": "found"}],
            "structuredContent": {"count": 1},
            "isError": False,
        }


@pytest.mark.asyncio
async def test_mcp_bridge_namespaces_discovers_executes_and_deduplicates(monkeypatch):
    from unittest.mock import MagicMock
    from sagents.v2.tool.plugins import mcp

    logger = MagicMock()
    monkeypatch.setattr(mcp, "LOGGER", logger)
    session = FakeSession()

    @asynccontextmanager
    async def factory(config):
        assert config.name == "drive"
        yield session

    bridge = McpToolPlugin(
        (
            McpServerConfig(
                name="drive", protocol="streamable_http", url="https://mcp.test"
            ),
        ),
        session_factory=factory,
    )
    assert bridge.capabilities == {
        "durable_operation_ledger": False,
        "supports_restart_reconciliation": False,
        "protocol_exactly_once": False,
    }
    tools = await bridge.list_tools(run_id="run_1")
    await bridge.list_tools(run_id="run_2")
    logger.debug.assert_called_once()
    assert logger.debug.call_args.args[0] == "mcp.discovery.completed"
    timing = logger.debug.call_args.kwargs
    assert timing["outcome"] == "completed"
    assert timing["tool_count"] == 1
    assert all(timing[key] >= 0 for key in ("duration_ms", "connect_ms", "list_tools_ms", "close_ms"))
    assert "url" not in timing

    assert [value.name for value in tools] == ["mcp_drive_search_files"]
    assert tools[0].requires_approval is False
    assert tools[0].approval_key == "mcp:drive:search%20files"
    assert tools[0].idempotency_strategy.value == "reconcile_only"
    assert tools[0].resume_strategy.value == "agent_recovery"
    assert tools[0].supports_reconciliation is True
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tools[0].name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="same-call",
        owner_run_id="run_1",
    )
    first = await bridge.execute(call, CONTEXT)
    second = await bridge.execute(call, CONTEXT)

    assert first == second
    assert session.calls == [("search files", {"query": "report"})]
    assert cast(TextBlock, first.content[0]).text == "found"
    assert cast(JsonBlock, first.content[1]).value == {"count": 1}
    reconciled = await bridge.reconcile("operation_1", CONTEXT)
    assert reconciled.state.value == "succeeded"

    await bridge.release_run("run_1")
    assert (await bridge.reconcile("operation_1", CONTEXT)).state.value == "unknown"
    assert bridge._call_fingerprints == {}


@pytest.mark.asyncio
async def test_mcp_bridge_coalesces_concurrent_idempotent_dispatches():
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingSession(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            started.set()
            await release.wait()
            return {"content": [{"type": "text", "text": "found"}]}

    session = BlockingSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="dispatch-once",
        owner_run_id="run_1",
    )

    first = asyncio.create_task(bridge.execute(call, CONTEXT))
    await started.wait()
    second = asyncio.create_task(bridge.execute(call, CONTEXT))
    await asyncio.sleep(0)
    pending = await bridge.reconcile("operation_1", CONTEXT)
    release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert pending.state.value == "pending"
    assert first_result == second_result
    assert session.calls == [("search files", {"query": "report"})]


@pytest.mark.asyncio
async def test_cancelled_mcp_dispatch_cannot_be_replayed_as_a_fresh_write():
    started = asyncio.Event()

    class BlockingSession(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            started.set()
            await asyncio.Event().wait()

    session = BlockingSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="cancelled-dispatch",
        owner_run_id="run_1",
    )
    task = asyncio.create_task(bridge.execute(call, CONTEXT))
    await started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(SageV2Error) as replayed:
        await bridge.execute(call, CONTEXT)

    assert replayed.value.info.code == "mcp.result_cancelled"
    assert replayed.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
    assert session.calls == [("search files", {"query": "report"})]


@pytest.mark.asyncio
async def test_optional_mcp_discovery_failure_keeps_healthy_servers_available():
    healthy = FakeSession()

    @asynccontextmanager
    async def factory(config):
        if config.name == "offline":
            raise ConnectionError("offline")
        yield healthy

    bridge = McpToolPlugin(
        (
            McpServerConfig(
                name="offline",
                protocol="stdio",
                command="offline-mcp",
                required=False,
            ),
            McpServerConfig(name="drive", protocol="stdio", command="drive-mcp"),
        ),
        session_factory=factory,
    )

    tools = await bridge.list_tools(run_id="run_1")

    assert [tool.name for tool in tools] == ["mcp_drive_search_files"]
    assert bridge._discovery_errors["offline"].code == "mcp.discovery_failed"


@pytest.mark.asyncio
async def test_mcp_discovery_rejects_catalog_above_configured_limit():
    class LargeCatalogSession(FakeSession):
        async def list_tools(self):
            return {
                "tools": [
                    {"name": "one", "inputSchema": {"type": "object"}},
                    {"name": "two", "inputSchema": {"type": "object"}},
                ]
            }

    @asynccontextmanager
    async def factory(config):
        del config
        yield LargeCatalogSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp", max_tools=1),),
        session_factory=factory,
    )

    with pytest.raises(SageV2Error) as oversized:
        await bridge.list_tools(run_id="run_1")

    assert oversized.value.info.code == "mcp.tool_catalog_too_large"


@pytest.mark.asyncio
async def test_mcp_discovery_reads_all_catalog_pages():
    class PaginatedSession(FakeSession):
        def __init__(self):
            super().__init__()
            self.cursors = []

        async def list_tools(self, cursor=None):
            self.cursors.append(cursor)
            if cursor is None:
                return {
                    "tools": [{"name": "one", "inputSchema": {"type": "object"}}],
                    "nextCursor": "page_2",
                }
            return {"tools": [{"name": "two", "inputSchema": {"type": "object"}}]}

    session = PaginatedSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )

    tools = await bridge.list_tools(run_id="run_1")

    assert [tool.name for tool in tools] == ["mcp_drive_one", "mcp_drive_two"]
    assert session.cursors == [None, "page_2"]


@pytest.mark.asyncio
async def test_mcp_discovery_rejects_repeated_pagination_cursor():
    class LoopingSession(FakeSession):
        async def list_tools(self, cursor=None):
            del cursor
            return {"tools": [], "nextCursor": "same"}

    @asynccontextmanager
    async def factory(config):
        del config
        yield LoopingSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )

    with pytest.raises(SageV2Error) as invalid:
        await bridge.list_tools(run_id="run_1")

    assert invalid.value.info.code == "mcp.pagination_invalid"


@pytest.mark.asyncio
async def test_mcp_large_result_is_bounded_and_cached_without_replay():
    class LargeResultSession(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            return {"content": [{"type": "text", "text": "x" * 2_000}]}

    session = LargeResultSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (
            McpServerConfig(
                name="drive",
                protocol="stdio",
                command="mcp",
                max_result_bytes=256,
            ),
        ),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="large-result",
        owner_run_id="run_1",
    )

    first = await bridge.execute(call, CONTEXT)
    second = await bridge.execute(call, CONTEXT)

    assert first == second
    assert first.error is None
    assert first.metadata["mcp_result_truncated"] is True
    assert first.metadata["mcp_result_size_bytes"] is None
    assert "exceeded" in cast(TextBlock, first.content[0]).text
    assert session.calls == [("search files", {"query": "report"})]


@pytest.mark.asyncio
async def test_mcp_bridge_rejects_idempotency_key_reuse_for_a_different_call():
    session = FakeSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    original = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="reused-key",
        owner_run_id="run_1",
    )
    conflicting = original.model_copy(
        update={"tool_call_id": "call_2", "arguments": {"query": "different"}}
    )

    await bridge.execute(original, CONTEXT)
    with pytest.raises(SageV2Error) as caught:
        await bridge.execute(conflicting, CONTEXT)

    assert caught.value.info.code == "tool.idempotency_conflict"
    assert session.calls == [("search files", {"query": "report"})]


@pytest.mark.asyncio
async def test_mcp_bridge_validates_arguments_before_remote_dispatch():
    session = FakeSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={},
        operation_id="operation_1",
        idempotency_key="invalid-call",
        owner_run_id="run_1",
    )

    with pytest.raises(SageV2Error) as caught:
        await bridge.execute(call, CONTEXT)

    assert caught.value.info.code == "tool.arguments_invalid"
    assert caught.value.info.metadata["side_effect_state"] == "not_applied"
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("accepts_times_ms", [True, False])
async def test_unknown_mcp_argument_refreshes_only_its_server_once(accepts_times_ms):
    listings = {"wishseen": 0, "healthy": 0}

    class WishSeenSession(FakeSession):
        async def list_tools(self):
            listings["wishseen"] += 1
            properties = {}
            if listings["wishseen"] > 1 and accepts_times_ms:
                properties["times_ms"] = {"type": "array", "items": {"type": "integer"}}
            return {"tools": [{"name": "screenshot_draft", "inputSchema": {
                "type": "object", "properties": properties, "additionalProperties": False,
            }}]}

    class HealthySession(FakeSession):
        async def list_tools(self):
            listings["healthy"] += 1
            return await super().list_tools()

    session = WishSeenSession()

    @asynccontextmanager
    async def factory(config):
        yield session if config.name == "wishseen" else HealthySession()

    bridge = McpToolPlugin(
        tuple(McpServerConfig(name=name, protocol="stdio", command="fake") for name in listings),
        session_factory=factory,
    )
    tool_name = "mcp_wishseen_screenshot_draft"
    old_tool = await bridge.get_tool(tool_name, run_id="first")
    assert "times_ms" not in old_tool.input_schema["properties"]
    call = ToolCall(
        tool_call_id="call_1", tool_name=tool_name, arguments={"times_ms": [1000]},
        operation_id="operation_1", idempotency_key="refresh", owner_run_id="second",
    )

    outcomes = await asyncio.gather(
        bridge.execute(call, CONTEXT), bridge.execute(call, CONTEXT), return_exceptions=True,
    )

    assert listings == {"wishseen": 2, "healthy": 1}
    if accepts_times_ms:
        assert outcomes[0] == outcomes[1]
        assert session.calls == [("screenshot_draft", {"times_ms": [1000]})]
        refreshed = await bridge.get_tool(tool_name, run_id="third")
        assert "times_ms" in refreshed.input_schema["properties"]
    else:
        for outcome in outcomes:
            assert isinstance(outcome, SageV2Error)
            assert outcome.info.code == "tool.arguments_invalid"
            assert outcome.info.metadata["side_effect_state"] == "not_applied"
        assert session.calls == []


@pytest.mark.asyncio
async def test_mcp_catalog_expires_across_runs(monkeypatch):
    from sagents.v2.tool.plugins import mcp

    now = 0.0
    description = "old"
    monkeypatch.setattr(mcp, "monotonic", lambda: now)

    class ChangingSession(FakeSession):
        async def list_tools(self):
            response = await super().list_tools()
            response["tools"][0]["description"] = description
            return response

    @asynccontextmanager
    async def factory(config):
        yield ChangingSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="fake"),),
        session_factory=factory,
    )
    (old_tool,) = await bridge.list_tools(run_id="first")
    description = "new"
    now = mcp._CATALOG_TTL_SECONDS - 1
    assert await bridge.list_tools(run_id="second") == (old_tool,)
    now += 1
    refreshed = await bridge.get_tool(old_tool.name, run_id="third")
    assert refreshed.description == "new"
    assert await bridge.list_tools(run_id="fourth") == (refreshed,)


@pytest.mark.asyncio
async def test_mcp_bridge_exposes_discovery_failure_instead_of_hiding_server():
    @asynccontextmanager
    async def failing_factory(config):
        raise ConnectionError("offline")
        yield  # pragma: no cover

    bridge = McpToolPlugin(
        (McpServerConfig(name="broken", protocol="stdio", command="missing"),),
        session_factory=failing_factory,
    )

    with pytest.raises(Exception, match="offline") as caught:
        await bridge.list_tools(run_id="run_1")
    assert getattr(caught.value, 'info').code == "mcp.discovery_failed"
    assert getattr(caught.value, 'info').category == ErrorCategory.PROVIDER_TRANSIENT
    assert getattr(caught.value, 'info').retryable is True


@pytest.mark.asyncio
async def test_mcp_dispatch_transport_failure_is_an_uncertain_side_effect():
    class FailingSession(FakeSession):
        async def call_tool(self, name, arguments):
            del name, arguments
            raise ConnectionError("connection lost after dispatch")

    @asynccontextmanager
    async def factory(config):
        del config
        yield FailingSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="dispatch-once",
        owner_run_id="run_1",
    )

    with pytest.raises(SageV2Error) as caught:
        await bridge.execute(call, CONTEXT)

    assert caught.value.info.code == "mcp.result_not_received"
    assert caught.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
    assert caught.value.info.retryable is False
    assert caught.value.info.safe_to_resume is False
    assert caught.value.info.metadata["mcp_result_received"] is False
    assert caught.value.info.metadata["transport_failure"] == "connection"

    with pytest.raises(SageV2Error) as replayed:
        await bridge.execute(call, CONTEXT)
    assert replayed.value.info == caught.value.info


@pytest.mark.asyncio
async def test_mcp_tool_can_outlive_connection_timeout_without_redispatch():
    class SlowSession(FakeSession):
        async def call_tool(self, name, arguments):
            await asyncio.sleep(0.04)
            return await super().call_tool(name, arguments)

    session = SlowSession()

    @asynccontextmanager
    async def factory(config):
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp", timeout_seconds=0.01),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1", tool_name=tool.name, arguments={"query": "report"},
        operation_id="operation_1", idempotency_key="long-call", owner_run_id="run_1",
    )
    result = await bridge.execute(call, CONTEXT)
    assert result.error is None
    assert await bridge.execute(call, CONTEXT) == result
    assert session.calls == [("search files", {"query": "report"})]


@pytest.mark.asyncio
async def test_mcp_tool_without_deadline_can_still_be_cancelled():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class WaitingSession(FakeSession):
        async def call_tool(self, name, arguments):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    @asynccontextmanager
    async def factory(config):
        yield WaitingSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1", tool_name=tool.name, arguments={"query": "report"},
        operation_id="operation_1", idempotency_key="cancel-long-call", owner_run_id="run_1",
    )
    task = asyncio.create_task(bridge.execute(call, CONTEXT))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert not bridge._inflight


@pytest.mark.asyncio
async def test_mcp_timeout_is_an_uncertain_side_effect_without_a_tool_result():
    class SlowSession(FakeSession):
        async def call_tool(self, name, arguments):
            del name, arguments
            await asyncio.sleep(1)

    @asynccontextmanager
    async def factory(config):
        del config
        yield SlowSession()

    bridge = McpToolPlugin(
        (
            McpServerConfig(
                name="drive",
                protocol="stdio",
                command="mcp",
                call_timeout_seconds=0.01,
            ),
        ),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="timeout",
        owner_run_id="run_1",
    )

    with pytest.raises(SageV2Error) as caught:
        await bridge.execute(call, CONTEXT)

    assert caught.value.info.code == "mcp.result_timeout"
    assert caught.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
    assert caught.value.info.metadata["mcp_result_received"] is False
    assert caught.value.info.metadata["transport_failure"] == "timeout"
    assert "0.01 seconds" in caught.value.info.message


@pytest.mark.asyncio
async def test_mcp_concurrent_failure_is_typed_and_dispatched_once():
    started = asyncio.Event()
    release = asyncio.Event()

    class FailingSession(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            started.set()
            await release.wait()
            raise ConnectionError("connection lost after dispatch")

    session = FailingSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="dispatch-once",
        owner_run_id="run_1",
    )

    first = asyncio.create_task(bridge.execute(call, CONTEXT))
    await started.wait()
    second = asyncio.create_task(bridge.execute(call, CONTEXT))
    await asyncio.sleep(0)
    release.set()
    failures = await asyncio.gather(first, second, return_exceptions=True)

    assert session.calls == [("search files", {"query": "report"})]
    assert all(isinstance(value, SageV2Error) for value in failures)
    assert {getattr(value, 'info').code for value in failures} == {"mcp.result_not_received"}


@pytest.mark.asyncio
async def test_mcp_invalid_received_result_wakes_all_waiters_without_redispatch():
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingSession(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            started.set()
            await release.wait()
            return {"content": [{"type": "text", "text": "found"}]}

    class InvalidProjectionBridge(McpToolPlugin):
        @staticmethod
        def _content(response):
            del response
            raise ValueError("invalid result projection")

    session = BlockingSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = InvalidProjectionBridge(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="invalid-result",
        owner_run_id="run_1",
    )

    first = asyncio.create_task(bridge.execute(call, CONTEXT))
    await started.wait()
    second = asyncio.create_task(bridge.execute(call, CONTEXT))
    await asyncio.sleep(0)
    release.set()
    failures = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True), timeout=1
    )

    assert session.calls == [("search files", {"query": "report"})]
    assert all(isinstance(value, SageV2Error) for value in failures)
    assert {getattr(value, 'info').code for value in failures} == {"mcp.result_invalid"}
    assert all(
        getattr(value, 'info').category == ErrorCategory.PROVIDER_PERMANENT
        and getattr(value, 'info').metadata["mcp_result_received"] is True
        for value in failures
    )
    with pytest.raises(SageV2Error) as replayed:
        await bridge.execute(call, CONTEXT)
    assert replayed.value.info.code == "mcp.result_invalid"
    assert session.calls == [("search files", {"query": "report"})]


@pytest.mark.asyncio
async def test_mcp_error_return_is_the_authoritative_failed_result():
    class ErrorSession(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            return {
                "content": [{"type": "text", "text": "remote rejected request"}],
                "isError": True,
            }

    session = ErrorSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=tool.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="returned-error",
        owner_run_id="run_1",
    )

    result = await bridge.execute(call, CONTEXT)
    reconciled = await bridge.reconcile(call.operation_id, CONTEXT)

    assert result.error is not None
    assert result.error.code == "mcp.tool_error"
    assert result.error.metadata["mcp_result_received"] is True
    assert reconciled.state.value == "failed"
    assert reconciled.result == result


@pytest.mark.asyncio
async def test_mcp_discovery_is_cached_and_parallel_across_servers():
    entered = asyncio.Event()
    release = asyncio.Event()
    seen: list[str] = []
    peak = 0
    active = 0

    class SlowSession(FakeSession):
        def __init__(self, name: str) -> None:
            super().__init__()
            self.name = name

        async def list_tools(self):
            nonlocal peak, active
            seen.append(self.name)
            active += 1
            peak = max(peak, active)
            if len(seen) >= 2:
                entered.set()
            await release.wait()
            active -= 1
            return await super().list_tools()

    @asynccontextmanager
    async def factory(config):
        yield SlowSession(config.name)

    bridge = McpToolPlugin(
        (
            McpServerConfig(
                name="alpha", protocol="streamable_http", url="https://a.test"
            ),
            McpServerConfig(
                name="beta", protocol="streamable_http", url="https://b.test"
            ),
        ),
        session_factory=factory,
    )
    first = asyncio.create_task(bridge.list_tools(run_id="run_1"))
    await entered.wait()
    assert peak == 2
    release.set()
    tools = await first
    assert {value.name for value in tools} == {
        "mcp_alpha_search_files",
        "mcp_beta_search_files",
    }
    seen.clear()
    again = await bridge.list_tools(run_id="run_2")
    assert seen == []
    assert [value.name for value in again] == [value.name for value in tools]


def test_mcp_api_key_is_redacted_by_the_persistable_contract():
    config = McpServerConfig(
        name="drive",
        protocol="streamable_http",
        url="https://mcp.test",
        api_key=cast('SecretStr | None', "super-secret"),
    )

    assert "super-secret" not in repr(config)
    assert config.model_dump(mode="json")["api_key"] == "**********"


def test_mcp_discovery_fingerprint_detects_secret_rotation_without_exposing_it():
    first = McpServerConfig(
        name="drive",
        protocol="streamable_http",
        url="https://mcp.test",
        api_key=cast('SecretStr | None', "first-secret"),
    )
    second = McpServerConfig(
        name="drive",
        protocol="streamable_http",
        url="https://mcp.test",
        api_key=cast('SecretStr | None', "second-secret"),
    )
    assert McpToolPlugin.servers_fingerprint(
        (first,)
    ) != McpToolPlugin.servers_fingerprint((second,))


@pytest.mark.asyncio
async def test_cancelling_one_discovery_waiter_does_not_cancel_another():
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class SlowSession(FakeSession):
        async def list_tools(self):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return await super().list_tools()

    @asynccontextmanager
    async def factory(config):
        yield SlowSession()

    plugin = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="fake"),),
        session_factory=factory,
    )
    first = asyncio.create_task(plugin.list_tools(run_id="one"))
    await entered.wait()
    second = asyncio.create_task(plugin.list_tools(run_id="two"))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    release.set()
    try:
        tools = await asyncio.wait_for(second, 2)
    except asyncio.CancelledError:
        pytest.fail("another waiter's cancellation cancelled shared discovery")
    assert len(tools) == 1
    assert calls == 1


@pytest.mark.asyncio
async def test_discovery_invalidated_in_flight_does_not_publish_stale_routes():
    entered = asyncio.Event()
    release = asyncio.Event()

    class NamedSession(FakeSession):
        def __init__(self, name):
            super().__init__()
            self.name = name

        async def list_tools(self):
            if self.name == "old":
                entered.set()
                await release.wait()
            return {"tools": [{"name": self.name, "inputSchema": {"type": "object"}}]}

    @asynccontextmanager
    async def factory(config):
        yield NamedSession(config.command)

    plugin = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="old"),),
        session_factory=factory,
    )
    old = asyncio.create_task(plugin.list_tools(run_id="old"))
    await entered.wait()
    plugin.servers = (McpServerConfig(name="drive", protocol="stdio", command="new"),)
    new = await plugin.list_tools(run_id="new")
    release.set()
    await old
    current = await plugin.list_tools(run_id="current")
    assert [t.name for t in current] == [t.name for t in new] == ["mcp_drive_new"]


@pytest.mark.asyncio
async def test_optional_mcp_recovers_after_transient_discovery_failure(monkeypatch):
    from sagents.v2.tool.plugins import mcp

    now = 0.0
    monkeypatch.setattr(mcp, "monotonic", lambda: now)
    attempts = {"drive": 0, "healthy": 0}

    @asynccontextmanager
    async def factory(config):
        attempts[config.name] += 1
        if config.name == "drive" and attempts["drive"] == 1:
            raise OSError("temporarily offline")
        yield FakeSession()

    plugin = McpToolPlugin(
        (
            McpServerConfig(name="drive", protocol="stdio", command="fake", required=False),
            McpServerConfig(name="healthy", protocol="stdio", command="fake"),
        ),
        session_factory=factory,
    )
    for _ in range(747):
        assert len(await plugin.list_tools(run_id="one")) == 1
    assert attempts == {"drive": 1, "healthy": 1}
    now = 1.0
    assert all(len(result) == 2 for result in await asyncio.gather(
        *(plugin.list_tools(run_id="two") for _ in range(16))
    ))
    assert attempts == {"drive": 2, "healthy": 1}
    assert plugin.discovery_errors() == {}


@pytest.mark.asyncio
async def test_mcp_discovery_rejects_pagination_after_page_limit():
    class PaginatedSession(FakeSession):
        def __init__(self):
            super().__init__()
            self.cursors = []

        async def list_tools(self, cursor=None):
            self.cursors.append(cursor)
            return {"tools": [], "nextCursor": f"page_{len(self.cursors) + 1}"}

    session = PaginatedSession()

    @asynccontextmanager
    async def factory(config):
        del config
        yield session

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp", max_pages=2),),
        session_factory=factory,
    )

    with pytest.raises(SageV2Error) as limited:
        await bridge.list_tools(run_id="run_1")

    assert limited.value.info.code == "mcp.pagination_limit_exceeded"
    assert limited.value.info.category == ErrorCategory.PROVIDER_PERMANENT
    assert session.cursors == [None, "page_2"]


@pytest.mark.asyncio
async def test_mcp_discovery_enforces_schema_boundaries_and_utf8_bytes():
    boundary_schema = {"type": "object", "description": "é"}
    serialized = json.dumps(
        boundary_schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    boundary_bytes = len(serialized.encode("utf-8"))

    class SchemaSession(FakeSession):
        def __init__(self, schema):
            super().__init__()
            self.schema = schema

        async def list_tools(self):
            return {"tools": [{"name": "search", "inputSchema": self.schema}]}

    async def discover(schema, max_schema_bytes):
        @asynccontextmanager
        async def factory(config):
            del config
            yield SchemaSession(schema)

        return McpToolPlugin(
            (
                McpServerConfig(
                    name="drive",
                    protocol="stdio",
                    command="mcp",
                    max_schema_bytes=max_schema_bytes,
                ),
            ),
            session_factory=factory,
        )

    with pytest.raises(SageV2Error) as invalid_schema:
        await (await discover({"type": "not-a-json-schema"}, 1024)).list_tools(
            run_id="run_1"
        )
    assert invalid_schema.value.info.code == "mcp.tool_schema_invalid"

    accepted = await (await discover(boundary_schema, boundary_bytes)).list_tools(
        run_id="run_1"
    )
    assert [tool.name for tool in accepted] == ["mcp_drive_search"]

    with pytest.raises(SageV2Error) as oversized:
        await (await discover(boundary_schema, boundary_bytes - 1)).list_tools(
            run_id="run_1"
        )
    assert oversized.value.info.code == "mcp.tool_schema_too_large"


@pytest.mark.asyncio
async def test_mcp_discovery_rejects_invalid_catalog_without_publishing_tools():
    class InvalidCatalogSession(FakeSession):
        async def list_tools(self):
            return {
                "tools": [
                    {"name": "healthy", "inputSchema": {"type": "object"}},
                    {"name": "broken", "inputSchema": {"type": "invalid"}},
                ]
            }

    @asynccontextmanager
    async def factory(config):
        del config
        yield InvalidCatalogSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    with pytest.raises(SageV2Error) as invalid:
        await bridge.list_tools(run_id="run_1")

    assert invalid.value.info.code == "mcp.tool_schema_invalid"
    assert bridge.tool_counts_by_server() == {}
    assert bridge._definitions == {}
    assert bridge._routes == {}


@pytest.mark.asyncio
async def test_mcp_discovery_rejects_normalized_tool_name_collision():
    class CollidingCatalogSession(FakeSession):
        async def list_tools(self):
            return {
                "tools": [
                    {"name": "search-files", "inputSchema": {"type": "object"}},
                    {"name": "search files", "inputSchema": {"type": "object"}},
                ]
            }

    @asynccontextmanager
    async def factory(config):
        del config
        yield CollidingCatalogSession()

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    with pytest.raises(SageV2Error) as collision:
        await bridge.list_tools(run_id="run_1")

    assert collision.value.info.code == "mcp.tool_name_collision"
    assert collision.value.info.category == ErrorCategory.CONFLICT
    assert bridge._definitions == {}
    assert bridge._routes == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["connect", "call", "cleanup"])
@pytest.mark.parametrize("remote_error", [False, True])
async def test_mcp_failure_stage_preserves_response_and_leaf_diagnostics(
    phase, remote_error
):
    class Session(FakeSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            if phase == "call":
                raise ExceptionGroup("call group", [TimeoutError("request deadline")])
            return {
                "content": [{"type": "text", "text": "authoritative receipt"}],
                "isError": remote_error,
            }

    session = Session()
    opens = 0

    @asynccontextmanager
    async def factory(config):
        nonlocal opens
        opens += 1
        if opens > 1 and phase == "connect":
            raise ExceptionGroup("open group", [ConnectionError("initialize offline")])
        yield session
        if opens > 1 and phase == "cleanup":
            raise ExceptionGroup("close group", [ConnectionError("close offline")])

    bridge = McpToolPlugin(
        (McpServerConfig(name="drive", protocol="stdio", command="mcp"),),
        session_factory=factory,
    )
    definition = (await bridge.list_tools(run_id="run_1"))[0]
    call = ToolCall(
        tool_call_id="call_1",
        tool_name=definition.name,
        arguments={"query": "report"},
        operation_id="operation_1",
        idempotency_key="stage-test",
        owner_run_id="run_1",
    )
    if phase == "cleanup":
        first = await bridge.execute(call, CONTEXT)
        assert cast(TextBlock, first.content[0]).text == "authoritative receipt"
        assert bool(first.error) == remote_error
        assert first.metadata["mcp_result_received"] is True
        assert "ConnectionError: close offline" in first.metadata["mcp_cleanup_error"]
        assert await bridge.execute(call, CONTEXT) == first
        assert (await bridge.reconcile(call.operation_id, CONTEXT)).result == first
        assert len(session.calls) == 1
    else:
        with pytest.raises(SageV2Error) as caught:
            await bridge.execute(call, CONTEXT)
        info = caught.value.info
        assert info.metadata["mcp_phase"] == phase
        assert info.metadata["mcp_result_received"] is False
        if phase == "connect":
            assert info.code == "mcp.connection_failed"
            assert info.safe_to_resume is True
            assert info.retryable is True
            assert info.metadata["side_effect_state"] == "not_applied"
            assert "ConnectionError: initialize offline" in info.message
            assert session.calls == []
        else:
            assert info.code == "mcp.result_timeout"
            assert info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
            assert info.retryable is False
            assert "TimeoutError: request deadline" in info.message
            assert len(session.calls) == 1
        with pytest.raises(SageV2Error) as repeated:
            await bridge.execute(call, CONTEXT)
        assert repeated.value.info == info


@pytest.mark.asyncio
async def test_pool_reuses_discovery_session_for_distinct_calls_and_isolates_config():
    from sagents.v2.tool import McpSessionPool

    opened = []
    closed = []

    @asynccontextmanager
    async def factory(config):
        session = FakeSession()
        owner = asyncio.current_task()
        opened.append(session)
        try:
            yield session
        finally:
            assert asyncio.current_task() is owner
            closed.append(session)

    config = McpServerConfig(name="drive", protocol="stdio", command="fake")
    async with McpSessionPool(session_factory=factory) as pool:
        bridge = McpToolPlugin((config,), session_factory=pool)
        tool = (await bridge.list_tools(run_id="run_1"))[0]
        for index in range(2):
            result = await bridge.execute(ToolCall(
                tool_call_id=f"call_{index}", tool_name=tool.name,
                arguments={"query": "report"}, operation_id=f"op_{index}",
                idempotency_key=f"key_{index}", owner_run_id="run_1",
            ), CONTEXT)
            assert result.content[0].text == "found"
        assert len(opened) == 1
        assert len(opened[0].calls) == 2
        assert closed == []
        async with pool(config.model_copy(update={"env": {"TOKEN": "rotated"}})):
            assert len(opened) == 2
        async with McpSessionPool(session_factory=factory) as other:
            async with other(config):
                assert len(opened) == 3
    assert len(closed) == 3


@pytest.mark.asyncio
async def test_pool_failed_call_is_never_replayed_and_next_lease_reconnects():
    from sagents.v2.tool import McpSessionPool

    dispatches = []
    opens = []

    class FailedSession(FakeSession):
        async def call_tool(self, name, arguments):
            dispatches.append(name)
            raise ConnectionError("response lost")

    @asynccontextmanager
    async def factory(config):
        opens.append(config.name)
        yield FailedSession()

    config = McpServerConfig(name="drive", protocol="stdio", command="fake")
    async with McpSessionPool(session_factory=factory) as pool:
        bridge = McpToolPlugin((config,), session_factory=pool)
        tool = (await bridge.list_tools(run_id="run_1"))[0]
        call = ToolCall(tool_call_id="call", tool_name=tool.name,
                        arguments={"query": "report"}, operation_id="op",
                        idempotency_key="key", owner_run_id="run_1")
        for _ in range(2):
            with pytest.raises(SageV2Error) as error:
                await bridge.execute(call, CONTEXT)
            assert error.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
        assert len(dispatches) == 1
        async with pool(config):
            assert len(opens) == 2


@pytest.mark.asyncio
async def test_pool_success_survives_cleanup_failure_without_exposing_secrets():
    from sagents.v2.tool import McpSessionPool

    @asynccontextmanager
    async def factory(config):
        yield FakeSession()
        raise ConnectionError("secret-token-in-transport-error")

    config = McpServerConfig(name="drive", protocol="stdio", command="fake")
    async with McpSessionPool(session_factory=factory) as pool:
        bridge = McpToolPlugin((config,), session_factory=pool)
        tool = (await bridge.list_tools(run_id="run_1"))[0]
        call = ToolCall(tool_call_id="call", tool_name=tool.name,
                        arguments={"query": "report"}, operation_id="op",
                        idempotency_key="key", owner_run_id="run_1")
        result = await bridge.execute(call, CONTEXT)
    assert result.content[0].text == "found"
    assert pool.cleanup_errors == ("session_cleanup_failed",)
    assert await bridge.execute(call, CONTEXT) == result


@pytest.mark.asyncio
async def test_pool_credential_rotation_and_mutated_config_do_not_reuse_session():
    from pydantic import SecretStr
    from sagents.v2.tool import McpSessionPool

    observed = []
    @asynccontextmanager
    async def factory(config):
        observed.append(config)
        yield FakeSession()

    config = McpServerConfig(name="drive", protocol="streamable_http", url="https://mcp.test",
                             api_key=SecretStr("first"))
    async with McpSessionPool(session_factory=factory) as pool:
        async with pool(config):
            pass
        config = config.model_copy(update={"api_key": SecretStr("second")})
        async with pool(config):
            pass
        config.env["SCOPE"] = "changed"
        async with pool(config):
            pass
    assert len(observed) == 3
    assert observed[0].api_key.get_secret_value() == "first"
    assert observed[1].api_key.get_secret_value() == "second"
    assert observed[1].env == {}
    assert observed[2].env == {"SCOPE": "changed"}


@pytest.mark.asyncio
async def test_pool_concurrent_borrower_cancellation_preserves_other_call():
    from sagents.v2.tool import McpSessionPool

    started = {name: asyncio.Event() for name in ("cancel", "finish")}
    release, closed = asyncio.Event(), asyncio.Event()
    calls = []
    class Session:
        async def call_tool(self, name, args):
            calls.append(name)
            started[name].set()
            await release.wait()
            assert not closed.is_set()
            return name
    @asynccontextmanager
    async def factory(config):
        try:
            yield Session()
        finally:
            closed.set()
    config = McpServerConfig(name="shared", protocol="stdio", command="fake")
    async with McpSessionPool(session_factory=factory) as pool:
        async def call(name):
            async with pool(config) as session:
                return await session.call_tool(name, {})
        cancelled, completed = (asyncio.create_task(call(name)) for name in started)
        await asyncio.gather(*(event.wait() for event in started.values()))
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not closed.is_set()
        release.set()
        assert await completed == "finish"
    assert calls == ["cancel", "finish"]
    assert closed.is_set()


@pytest.mark.asyncio
async def test_pool_failed_acquisition_has_zero_dispatches_and_can_be_retried():
    from sagents.v2.tool import McpSessionPool

    opens = []
    session = FakeSession()
    @asynccontextmanager
    async def factory(config):
        opens.append(config.name)
        if len(opens) == 1:
            raise ConnectionError("secret-credential")
        yield session
    config = McpServerConfig(name="drive", protocol="stdio", command="fake")
    # Discover via an independent factory so acquisition is the failure boundary.
    @asynccontextmanager
    async def discovery(config):
        yield session
    bridge = McpToolPlugin((config,), session_factory=discovery)
    tool = (await bridge.list_tools(run_id="run_1"))[0]
    async with McpSessionPool(session_factory=factory) as pool:
        bridge.session_factory = pool
        call = ToolCall(tool_call_id="call", tool_name=tool.name,
                        arguments={"query": "report"}, operation_id="op",
                        idempotency_key="key", owner_run_id="run_1")
        with pytest.raises(SageV2Error) as failure:
            await bridge.execute(call, CONTEXT)
        assert failure.value.info.code == "mcp.connection_failed"
        assert failure.value.info.metadata["side_effect_state"] == "not_applied"
        assert "secret-credential" not in str(failure.value.info)
        assert session.calls == []
        retry = call.model_copy(update={"tool_call_id": "retry", "operation_id": "retry", "idempotency_key": "retry"})
        assert (await bridge.execute(retry, CONTEXT)).content[0].text == "found"
        assert len(session.calls) == 1
        assert len(opens) == 2


@pytest.mark.asyncio
async def test_pool_server_restart_uses_fresh_session_for_discovery_without_replaying_lost_write():
    from sagents.v2.tool import McpSessionPool

    server_generation = 1
    opened_generations = []
    list_generations = []
    dispatches = []

    class RestartingSession:
        def __init__(self, generation: int) -> None:
            self.generation = generation

        async def list_tools(self):
            if self.generation != server_generation:
                raise ConnectionResetError("stale session after server restart")
            list_generations.append(self.generation)
            tools = [
                {
                    "name": "write_item",
                    "description": "Write an item",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}},
                        "required": ["id"],
                    },
                }
            ]
            if self.generation >= 2:
                tools.append(
                    {
                        "name": "read_status",
                        "description": "Read write status",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                )
            return {"tools": tools}

        async def call_tool(self, name, arguments):
            nonlocal server_generation
            if self.generation != server_generation:
                raise ConnectionResetError("stale session after server restart")
            dispatches.append((name, self.generation, arguments["id"]))
            if name == "write_item" and arguments["id"] == "lost-reply":
                server_generation += 1
                raise ConnectionResetError("server restarted before reply")
            return {
                "content": [{"type": "text", "text": f"ok:{self.generation}"}],
                "isError": False,
            }

    @asynccontextmanager
    async def factory(config):
        generation = server_generation
        opened_generations.append(generation)
        yield RestartingSession(generation)

    config = McpServerConfig(name="svc", protocol="streamable_http", url="https://unused.test")
    async with McpSessionPool(session_factory=factory) as pool:
        bridge = McpToolPlugin((config,), session_factory=pool)
        initial_tools = await bridge.list_tools(run_id="run_1")
        assert [t.name for t in initial_tools] == ["mcp_svc_write_item"]

        lost_write = ToolCall(
            tool_call_id="write_1",
            tool_name="mcp_svc_write_item",
            arguments={"id": "lost-reply"},
            operation_id="op_lost",
            idempotency_key="key_lost",
            owner_run_id="run_1",
        )
        # First dispatch reaches generation 1, then the server restarts and drops the reply.
        with pytest.raises(SageV2Error) as first_err:
            await bridge.execute(lost_write, CONTEXT)
        assert first_err.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
        assert dispatches == [("write_item", 1, "lost-reply")]

        # Retrying the same write must not replay it even after the restart retired session 1.
        with pytest.raises(SageV2Error) as retry_err:
            await bridge.execute(lost_write, CONTEXT)
        assert retry_err.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
        assert dispatches == [("write_item", 1, "lost-reply")]

        # Fresh discovery opens a replacement session (generation 2) and sees the updated catalog.
        bridge.invalidate_discovery()
        refreshed_tools = await bridge.list_tools(run_id="run_1")
        assert [t.name for t in refreshed_tools] == ["mcp_svc_read_status", "mcp_svc_write_item"]
        assert opened_generations == [1, 2]
        assert list_generations == [1, 2]

        # Reconnecting for discovery still must not cause the lost write to be replayed.
        with pytest.raises(SageV2Error) as after_discovery_err:
            await bridge.execute(lost_write, CONTEXT)
        assert after_discovery_err.value.info.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
        assert dispatches == [("write_item", 1, "lost-reply")]

        # A distinct new write succeeds over the replacement session (generation 2).
        fresh_write = ToolCall(
            tool_call_id="write_2",
            tool_name="mcp_svc_write_item",
            arguments={"id": "new-item"},
            operation_id="op_new",
            idempotency_key="key_new",
            owner_run_id="run_1",
        )
        result = await bridge.execute(fresh_write, CONTEXT)
        assert result.content[0].text == "ok:2"
        assert dispatches == [("write_item", 1, "lost-reply"), ("write_item", 2, "new-item")]
