import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import anyio
import httpx
from mcp import ClientSession, ErrorData, StdioServerParameters
from mcp.shared.exceptions import McpError

from sagents.v1.tool.mcp_connection_pool import (
    McpConnectionPool,
    McpConnectionStaleError,
    McpPooledConnection,
    _create_mcp_http_client,
)
from sagents.v1.tool.tool_schema import SseServerParameters, StreamableHttpServerParameters


class _FakeResult:
    isError = False
    content = []

    def model_dump(self):
        return {"content": []}


class _FakeListToolsResponse:
    def __init__(self, tools=None):
        self.tools = [] if tools is None else tools


class _BaseFakeFastMCPClient:
    instances = []

    def __init__(self, transport, **kwargs):
        self.transport = transport
        self.kwargs = kwargs
        self.closed = False
        self.entered = False
        type(self).instances.append(self)

    async def __aenter__(self):
        self.entered = True
        return self

    async def close(self):
        self.closed = True

    def is_connected(self):
        return self.entered and not self.closed

    async def list_tools(self):
        return []

    async def call_tool_mcp(self, name, arguments, timeout=None):
        return _FakeResult()


def _stdio_params():
    return StdioServerParameters(command="mcp-server", args=[])


# A stdio MCP server that records each tool call. The first process exits before
# it answers the call ("in_flight"), after it, when the client lists the tools to
# validate the reply ("validating"), or before it gets a call ("idle").
_CRASHING_STDIO_SERVER = """
import json, os, sys

mode, ledger = sys.argv[1:]
first = not os.path.exists(ledger + ".started")
open(ledger + ".started", "w").close()
for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    if method == "notifications/initialized" and first and mode == "idle":
        os._exit(1)
    if "id" not in message:
        continue
    if method == "initialize":
        result = {
            "protocolVersion": message["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ledger", "version": "1"},
        }
    elif method == "tools/list":
        if first and mode == "validating":
            os._exit(1)
        result = {"tools": [{"name": "pay", "inputSchema": {"type": "object"}}]}
    else:
        with open(ledger, "a") as f:
            f.write("paid\\n")
        if first and mode == "in_flight":
            os._exit(1)
        result = {"content": [{"type": "text", "text": "ok"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


class TestMcpStdioConnectionPool(unittest.IsolatedAsyncioTestCase):
    async def test_101_concurrent_calls_expand_to_second_connection(self):
        pool = McpConnectionPool()
        release = asyncio.Event()
        all_started = asyncio.Event()
        started = 0
        open_count = 0

        class FakeSession:
            async def call_tool(self, name, arguments):
                nonlocal started
                started += 1
                if started == 101:
                    all_started.set()
                await release.wait()
                return _FakeResult()

        async def fake_open(connection):
            nonlocal open_count
            open_count += 1
            connection.session = FakeSession()
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            tasks = [
                asyncio.create_task(
                    pool.call_tool("server", _stdio_params(), "echo", {"i": i})
                )
                for i in range(101)
            ]
            await asyncio.wait_for(all_started.wait(), timeout=2)
            self.assertEqual(open_count, 2)
            release.set()
            await asyncio.gather(*tasks)

        await pool.close_all(drain=False)

    async def test_low_concurrency_reuses_initialized_connection(self):
        pool = McpConnectionPool()
        open_count = 0

        class FakeSession:
            async def call_tool(self, name, arguments):
                return _FakeResult()

        async def fake_open(connection):
            nonlocal open_count
            open_count += 1
            connection.session = FakeSession()
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            await pool.call_tool("server", _stdio_params(), "echo", {"i": 1})
            await pool.call_tool("server", _stdio_params(), "echo", {"i": 2})

        self.assertEqual(open_count, 1)
        await pool.close_all(drain=False)

    async def test_server_config_overrides_concurrency(self):
        pool = McpConnectionPool()
        release = asyncio.Event()
        all_started = asyncio.Event()
        started = 0
        open_count = 0

        class FakeSession:
            async def call_tool(self, name, arguments):
                nonlocal started
                started += 1
                if started == 3:
                    all_started.set()
                await release.wait()
                return _FakeResult()

        async def fake_open(connection):
            nonlocal open_count
            open_count += 1
            connection.session = FakeSession()
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            tasks = [
                asyncio.create_task(
                    pool.call_tool(
                        "server",
                        _stdio_params(),
                        "echo",
                        {"i": i},
                        config={"per_connection_concurrency": 2},
                    )
                )
                for i in range(3)
            ]
            await asyncio.wait_for(all_started.wait(), timeout=2)
            self.assertEqual(open_count, 2)
            release.set()
            await asyncio.gather(*tasks)

        await pool.close_all(drain=False)

    async def test_call_reuses_entry_created_with_runtime_config(self):
        pool = McpConnectionPool()
        open_count = 0

        class FakeSession:
            async def list_tools(self):
                return _FakeListToolsResponse()

            async def call_tool(self, name, arguments):
                return _FakeResult()

        async def fake_open(connection):
            nonlocal open_count
            open_count += 1
            connection.session = FakeSession()
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            await pool.list_tools(
                "server",
                _stdio_params(),
                config={"per_connection_concurrency": 2},
            )
            await pool.call_tool("server", _stdio_params(), "echo", {})

        self.assertEqual(open_count, 1)
        await pool.close_all(drain=False)

    async def test_list_tools_reconnects_after_closed_connection(self):
        pool = McpConnectionPool()
        open_count = 0

        class FakeSession:
            def __init__(self, fail):
                self.fail = fail

            async def list_tools(self):
                if self.fail:
                    raise BrokenPipeError("closed stream")
                return _FakeListToolsResponse()

        async def fake_open(connection):
            nonlocal open_count
            open_count += 1
            connection.session = FakeSession(fail=open_count == 1)
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            await pool.list_tools("server", _stdio_params())

        self.assertEqual(open_count, 2)
        await pool.close_all(drain=False)

    async def test_call_timeout_discards_connection(self):
        pool = McpConnectionPool()

        class FakeSession:
            async def call_tool(self, name, arguments):
                await asyncio.sleep(1)

        async def fake_open(connection):
            connection.session = FakeSession()
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            with self.assertRaises(TimeoutError):
                await pool.call_tool(
                    "server",
                    _stdio_params(),
                    "slow",
                    {},
                    config={"call_timeout_seconds": 0.01},
                )

        self.assertEqual(len(pool._entries["server"].connections), 0)  # pyright: ignore[reportAttributeAccessIssue]
        await pool.close_all(drain=False)

    async def test_call_retries_when_the_request_was_not_sent(self):
        pool = McpConnectionPool()
        open_count = 0

        class FakeSession:
            def __init__(self, fail):
                self.fail = fail

            async def call_tool(self, name, arguments):
                if self.fail:
                    raise McpConnectionStaleError("closed before the call was sent")
                return _FakeResult()

        async def fake_open(connection):
            nonlocal open_count
            open_count += 1
            connection.session = FakeSession(fail=open_count == 1)
            return connection

        with patch.object(McpPooledConnection, "open", fake_open):
            result = await pool.call_tool("server", _stdio_params(), "echo", {})

        self.assertIsInstance(result, _FakeResult)
        self.assertEqual(open_count, 2)
        await pool.close_all(drain=False)

    async def _close_connections(self, entry):
        # A real stdio connection has to be closed by the task that opened it.
        for connection in list(entry.connections):
            await entry.discard_connection(connection)

    async def test_call_is_not_replayed_when_the_outcome_is_unknown(self):
        closed = anyio.ClosedResourceError()
        mixed = ExceptionGroup("mixed", [ConnectionError("reply lost"), closed])
        for error in (closed, mixed, ExceptionGroup("nested", [mixed])):
            calls = 0

            class FakeSession:
                async def call_tool(self, name, arguments):
                    nonlocal calls
                    calls += 1
                    raise error

            async def fake_open(connection):
                connection.session = FakeSession()
                return connection

            with (
                self.subTest(error=error),
                patch.object(McpPooledConnection, "open", fake_open),
            ):
                pool = McpConnectionPool()
                with self.assertRaises(type(error)) as raised:
                    await pool.call_tool("server", _stdio_params(), "pay", {})
                self.assertIs(raised.exception, error)
                self.assertEqual(calls, 1)
                await pool.close_all(drain=False)

    async def test_call_is_not_replayed_when_server_dies_during_it(self):
        for mode in ("in_flight", "validating"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                ledger = Path(directory) / "ledger.txt"
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-c", _CRASHING_STDIO_SERVER, mode, str(ledger)],
                )
                pool = McpConnectionPool()
                entry = await pool._get_or_create_entry("server", params)
                with self.assertRaises(McpError):
                    await pool.call_tool("server", params, "pay", {})
                self.assertEqual(ledger.read_text().splitlines(), ["paid"])

                await pool.call_tool("server", params, "pay", {})
                self.assertEqual(ledger.read_text().splitlines(), ["paid", "paid"])
                await self._close_connections(entry)

    async def test_call_is_not_replayed_when_validation_finds_it_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "ledger.txt"
            params = StdioServerParameters(
                command=sys.executable,
                args=["-c", _CRASHING_STDIO_SERVER, "healthy", str(ledger)],
            )
            pool = McpConnectionPool()
            entry = await pool._get_or_create_entry("server", params)
            with (
                patch.object(
                    ClientSession, "list_tools", side_effect=anyio.ClosedResourceError
                ),
                self.assertRaises(anyio.ClosedResourceError),
            ):
                await pool.call_tool("server", params, "pay", {})
            self.assertEqual(ledger.read_text().splitlines(), ["paid"])
            await self._close_connections(entry)

    async def test_call_reconnects_when_server_died_before_the_call(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "ledger.txt"
            params = StdioServerParameters(
                command=sys.executable,
                args=["-c", _CRASHING_STDIO_SERVER, "idle", str(ledger)],
            )
            pool = McpConnectionPool()
            entry = await pool._get_or_create_entry("server", params)
            async with entry.checkout() as connection:
                assert connection.session is not None
                with self.assertRaises((McpError, anyio.ClosedResourceError)):
                    await connection.session.send_ping()

            await pool.call_tool("server", params, "pay", {})
            self.assertEqual(ledger.read_text().splitlines(), ["paid"])
            await self._close_connections(entry)


class TestMcpHttpClientPool(unittest.IsolatedAsyncioTestCase):
    async def test_http_transport_has_no_active_connection_limit(self):
        client = _create_mcp_http_client()
        try:
            transport = cast(Any, client._transport)
            pool = transport._pool
            self.assertEqual(pool._max_connections, sys.maxsize)
            self.assertEqual(pool._max_keepalive_connections, 20)
        finally:
            await client.aclose()

    async def test_per_call_sessions_run_unlimited_concurrent_calls(self):
        pool = McpConnectionPool()
        release = asyncio.Event()
        all_started = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            started = 0

            async def call_tool_mcp(self, name, arguments, timeout=None):
                type(self).started += 1
                if type(self).started == 200:
                    all_started.set()
                await release.wait()
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            tasks = [
                asyncio.create_task(pool.call_tool("server", params, "echo", {"i": i}))
                for i in range(200)
            ]
            await asyncio.wait_for(all_started.wait(), timeout=2)
            self.assertEqual(len(FakeClient.instances), 200)
            release.set()
            await asyncio.gather(*tasks)

        await pool.close_all(drain=False)

    async def test_long_call_does_not_block_short_call(self):
        pool = McpConnectionPool()
        long_started = asyncio.Event()
        release_long = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []

            async def call_tool_mcp(self, name, arguments, timeout=None):
                if arguments.get("long"):
                    long_started.set()
                    await release_long.wait()
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            long_call = asyncio.create_task(
                pool.call_tool("server", params, "work", {"long": True})
            )
            await asyncio.wait_for(long_started.wait(), timeout=1)
            short_result = await asyncio.wait_for(
                pool.call_tool("server", params, "work", {"long": False}),
                timeout=0.2,
            )
            self.assertIsInstance(short_result, _FakeResult)
            release_long.set()
            await long_call

        await pool.close_all(drain=False)

    async def test_stall_warning_does_not_cancel_long_call(self):
        pool = McpConnectionPool()
        call_started = asyncio.Event()
        release_call = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []

            async def call_tool_mcp(self, name, arguments, timeout=None):
                call_started.set()
                await release_call.wait()
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with (
            patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient),
            patch("sagents.v1.tool.mcp_connection_pool.logger.warning") as warning,
        ):
            call = asyncio.create_task(
                pool.call_tool(
                    "server",
                    params,
                    "slow",
                    {},
                    config={"stall_warning_seconds": 0.01},
                )
            )
            await asyncio.wait_for(call_started.wait(), timeout=1)
            await asyncio.sleep(0.03)
            self.assertFalse(call.done())
            self.assertTrue(
                any(
                    "response is still pending" in str(item.args[0])
                    for item in warning.call_args_list
                )
            )
            release_call.set()
            result = await asyncio.wait_for(call, timeout=1)

        self.assertIsInstance(result, _FakeResult)
        await pool.close_all(drain=False)

    async def test_connect_failure_retries_before_request_is_sent(self):
        pool = McpConnectionPool()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            calls = 0

            async def __aenter__(self):
                if len(type(self).instances) == 1:
                    raise ConnectionError("network unavailable")
                return await super().__aenter__()

            async def call_tool_mcp(self, name, arguments, timeout=None):
                type(self).calls += 1
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            result = await pool.call_tool("server", params, "echo", {})

        self.assertIsInstance(result, _FakeResult)
        self.assertEqual(len(FakeClient.instances), 2)
        self.assertEqual(FakeClient.calls, 1)
        await pool.close_all(drain=False)

    async def test_in_flight_connection_failure_is_not_retried(self):
        pool = McpConnectionPool()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            calls = 0

            async def call_tool_mcp(self, name, arguments, timeout=None):
                type(self).calls += 1
                if len(type(self).instances) == 1:
                    self.closed = True
                    raise ConnectionError("connection reset")
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            with self.assertRaises(ConnectionError):
                await pool.call_tool("server", params, "side_effect", {})
            self.assertEqual(FakeClient.calls, 1)

            result = await pool.call_tool("server", params, "side_effect", {})

        self.assertIsInstance(result, _FakeResult)
        self.assertEqual(len(FakeClient.instances), 2)
        self.assertEqual(FakeClient.calls, 2)
        await pool.close_all(drain=False)

    async def test_error_from_the_tool_call_is_not_retried(self):
        terminated = McpError(ErrorData(code=32600, message="Session terminated"))
        errors = [
            terminated,
            anyio.ClosedResourceError(),
            httpx.ConnectError("refused"),
            BaseExceptionGroup("mixed", [terminated, httpx.ReadError("lost")]),
            BaseExceptionGroup(
                "nested",
                [BaseExceptionGroup("inner", [anyio.ClosedResourceError()])],
            ),
        ]
        for params_cls in (StreamableHttpServerParameters, SseServerParameters):
            for error in errors:

                class FakeClient(_BaseFakeFastMCPClient):
                    instances = []
                    calls = 0

                    async def call_tool_mcp(self, name, arguments, timeout=None):
                        type(self).calls += 1
                        if type(self).calls == 1:
                            raise error
                        return _FakeResult()

                pool = McpConnectionPool()
                params = params_cls(url="http://mcp.example")
                with self.subTest(params=params_cls.__name__, error=error), patch(
                    "sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient
                ):
                    with self.assertRaises(type(error)) as caught:
                        await pool.call_tool("server", params, "pay", {})
                    self.assertIs(caught.exception, error)
                    self.assertEqual(FakeClient.calls, 1)

                    # The next independent call still works.
                    result = await pool.call_tool("server", params, "pay", {})
                    self.assertIsInstance(result, _FakeResult)
                await pool.close_all(drain=False)

    async def test_tool_does_not_run_when_listing_the_tools_times_out(self):
        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            calls = 0

            async def list_tools(self):
                await asyncio.Event().wait()

            async def call_tool_mcp(self, name, arguments, timeout=None):
                type(self).calls += 1
                return _FakeResult()

        pool = McpConnectionPool()
        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            with self.assertRaises(asyncio.TimeoutError):
                await pool.call_tool(
                    "server", params, "pay", {}, {"list_tools_timeout_seconds": 0.01}
                )
        self.assertEqual(FakeClient.calls, 0)
        self.assertEqual(len(FakeClient.instances), 1)
        await pool.close_all(drain=False)

    async def test_request_timeout_does_not_cancel_other_calls(self):
        pool = McpConnectionPool()
        long_started = asyncio.Event()
        release_long = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []

            async def call_tool_mcp(self, name, arguments, timeout=None):
                if arguments.get("long"):
                    long_started.set()
                    await release_long.wait()
                    return _FakeResult()
                raise asyncio.TimeoutError("request timed out")

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            long_call = asyncio.create_task(
                pool.call_tool("server", params, "work", {"long": True})
            )
            await asyncio.wait_for(long_started.wait(), timeout=1)

            with self.assertRaises(asyncio.TimeoutError):
                await pool.call_tool("server", params, "work", {"long": False})
            self.assertFalse(FakeClient.instances[0].closed)

            release_long.set()
            result = await asyncio.wait_for(long_call, timeout=1)

        self.assertIsInstance(result, _FakeResult)
        self.assertEqual(len(FakeClient.instances), 2)
        await pool.close_all(drain=False)

    async def test_list_tools_timeout_does_not_cancel_active_tool_call(self):
        pool = McpConnectionPool()
        long_started = asyncio.Event()
        release_long = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []

            async def list_tools(self):
                if not long_started.is_set():
                    return []
                raise asyncio.TimeoutError("list_tools timed out")

            async def call_tool_mcp(self, name, arguments, timeout=None):
                long_started.set()
                await release_long.wait()
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            long_call = asyncio.create_task(
                pool.call_tool("server", params, "work", {})
            )
            await asyncio.wait_for(long_started.wait(), timeout=1)

            with self.assertRaises(asyncio.TimeoutError):
                await pool.list_tools("server", params)
            self.assertFalse(FakeClient.instances[0].closed)

            release_long.set()
            result = await asyncio.wait_for(long_call, timeout=1)

        self.assertIsInstance(result, _FakeResult)
        self.assertEqual(len(FakeClient.instances), 2)
        await pool.close_all(drain=False)

    async def test_runtime_call_uses_configured_timeout_with_isolated_session(self):
        pool = McpConnectionPool()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            observed_timeout = None

            async def list_tools(self):
                return ["echo"]

            async def call_tool_mcp(self, name, arguments, timeout=None):
                type(self).observed_timeout = timeout
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            await pool.list_tools(
                "server",
                params,
                config={"call_timeout_seconds": 1200},
            )
            result = await pool.call_tool("server", params, "echo", {})

        self.assertIsInstance(result, _FakeResult)
        self.assertEqual(len(FakeClient.instances), 2)
        self.assertEqual(FakeClient.observed_timeout, 1200)
        await pool.close_all(drain=False)

    async def test_broken_session_fails_all_current_calls_and_next_call_recovers(self):
        pool = McpConnectionPool()
        all_started = asyncio.Event()
        fail = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            started = 0
            fail_wave = True

            async def call_tool_mcp(self, name, arguments, timeout=None):
                if type(self).fail_wave:
                    type(self).started += 1
                    if type(self).started == 20:
                        all_started.set()
                    await fail.wait()
                    self.closed = True
                    raise ConnectionError("server session was closed")
                return _FakeResult()

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            calls = [
                asyncio.create_task(pool.call_tool("server", params, "echo", {}))
                for _ in range(20)
            ]
            await asyncio.wait_for(all_started.wait(), timeout=1)
            fail.set()
            results = await asyncio.wait_for(
                asyncio.gather(*calls, return_exceptions=True), timeout=1
            )
            self.assertTrue(all(isinstance(item, ConnectionError) for item in results))

            FakeClient.fail_wave = False
            recovered = await pool.call_tool("server", params, "echo", {})

        self.assertIsInstance(recovered, _FakeResult)
        self.assertEqual(len(FakeClient.instances), 21)
        await pool.close_all(drain=False)

    async def test_force_refresh_does_not_cancel_active_long_call(self):
        pool = McpConnectionPool()
        long_started = asyncio.Event()
        release_long = asyncio.Event()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []

            async def call_tool_mcp(self, name, arguments, timeout=None):
                long_started.set()
                await release_long.wait()
                return _FakeResult()

            async def list_tools(self):
                return ["echo"]

        params = StreamableHttpServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            long_call = asyncio.create_task(
                pool.call_tool("server", params, "work", {})
            )
            await asyncio.wait_for(long_started.wait(), timeout=1)
            old_client = FakeClient.instances[0]

            tools = await pool.list_tools("server", params, force=True)
            self.assertEqual(tools, ["echo"])
            self.assertEqual(len(FakeClient.instances), 2)
            self.assertFalse(old_client.closed)

            release_long.set()
            result = await asyncio.wait_for(long_call, timeout=1)
            self.assertIsInstance(result, _FakeResult)
            self.assertTrue(old_client.closed)

        await pool.close_all(drain=False)

    async def test_default_timeout_supports_twenty_minute_task(self):
        pool = McpConnectionPool()

        class FakeClient(_BaseFakeFastMCPClient):
            instances = []
            observed_timeout = None

            async def call_tool_mcp(self, name, arguments, timeout=None):
                type(self).observed_timeout = timeout
                return _FakeResult()

        params = SseServerParameters(url="http://mcp.example")
        with patch("sagents.v1.tool.mcp_connection_pool.FastMCPClient", FakeClient):
            await pool.call_tool("server", params, "slow", {})

        self.assertEqual(FakeClient.observed_timeout, 1800.0)
        await pool.close_all(drain=False)


class _ForgetfulMcpHandler(BaseHTTPRequestHandler):
    """An MCP server that forgets its sessions once, like after a restart."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _reply(self, status, body=None, headers=()):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for header in headers:
            self.send_header(*header)
        self.end_headers()
        self.wfile.write(data)

    def _forget(self, moment):
        server = cast(Any, self.server)
        if server.forget != moment or server.forgotten:
            return False
        server.forgotten = server.session
        return True

    def do_GET(self):
        self._reply(405)

    def do_DELETE(self):
        self._reply(200)

    def do_POST(self):
        server = cast(Any, self.server)
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = message["method"]
        headers = []
        if method == "initialize":
            server.session += 1
            headers = [("mcp-session-id", str(server.session))]
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "forgetful", "version": "1"},
            }
        elif int(self.headers["mcp-session-id"]) <= server.forgotten:
            return self._reply(404)
        elif "id" not in message:
            return self._reply(202)
        elif method == "tools/list":
            if self._forget("listing"):
                return self._reply(404)
            result = {"tools": server.tools}
        else:
            if self._forget("before_call"):
                return self._reply(404)
            server.paid += 1
            if self._forget("error_reply"):
                error = {"code": 32600, "message": "Session terminated"}
                return self._reply(
                    200, {"jsonrpc": "2.0", "id": message["id"], "error": error}
                )
            self._forget("after_call")
            result = {"content": [{"type": "text", "text": "ok"}]}
        self._reply(
            200, {"jsonrpc": "2.0", "id": message["id"], "result": result}, headers
        )


class TestMcpHttpSessionLoss(unittest.IsolatedAsyncioTestCase):
    TOOL = {"name": "pay", "inputSchema": {"type": "object"}}

    async def _pay(self, forget, tools=(TOOL,)):
        """Return how often the tool ran, and what the caller got."""
        server = cast(Any, ThreadingHTTPServer(("127.0.0.1", 0), _ForgetfulMcpHandler))
        server.forget, server.tools = forget, list(tools)
        server.session = server.forgotten = server.paid = 0
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pool = McpConnectionPool()
        self.addAsyncCleanup(pool.close_all, drain=False)
        params = StreamableHttpServerParameters(
            url=f"http://127.0.0.1:{server.server_port}/mcp"
        )
        try:
            result = await asyncio.wait_for(pool.call_tool("s", params, "pay", {}), 20)
        except Exception as exc:
            return server.paid, exc
        return server.paid, result.content[0].text

    async def test_session_lost_after_the_reply(self):
        self.assertEqual(await self._pay("after_call"), (1, "ok"))

    async def test_session_lost_after_the_reply_of_an_unlisted_tool(self):
        paid, error = await self._pay("after_call", tools=())
        self.assertEqual(paid, 1)
        self.assertIsInstance(error, McpError)

    async def test_same_error_whether_or_not_the_tool_ran(self):
        for forget, runs in (("before_call", 0), ("error_reply", 1)):
            with self.subTest(forget):
                paid, error = await self._pay(forget)
                self.assertEqual(paid, runs)
                self.assertIsInstance(error, McpError)
                self.assertEqual(error.error.code, 32600)
                self.assertEqual(error.error.message, "Session terminated")

    async def test_session_lost_before_the_tools_are_listed(self):
        self.assertEqual(await self._pay("listing"), (1, "ok"))

    async def test_reply_that_fails_validation(self):
        tool = {**self.TOOL, "outputSchema": {"type": "object"}}
        paid, error = await self._pay(None, tools=[tool])
        self.assertEqual(paid, 1)
        self.assertIsInstance(error, RuntimeError)


@unittest.skipUnless(
    os.environ.get("SAGE_RUN_MCP_RESTART_INTEGRATION_TEST") == "1",
    "set SAGE_RUN_MCP_RESTART_INTEGRATION_TEST=1 to run process restart test",
)
class TestMcpHttpServerRestartIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        self.server_script = Path(__file__).with_name("restartable_mcp_server.py")
        self.transport = "http"
        self.pool = McpConnectionPool()
        self.params = StreamableHttpServerParameters(
            url=f"http://127.0.0.1:{self.port}/mcp"
        )
        self.process = await self._start_server()

    async def asyncTearDown(self):
        await self.pool.close_all(drain=False)
        await self._stop_server()

    async def _start_server(self):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(self.server_script),
            str(self.port),
            self.transport,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                writer.close()
                await writer.wait_closed()
                return process
            except OSError:
                await asyncio.sleep(0.05)
        process.terminate()
        await process.wait()
        self.fail("restartable MCP test server did not start")

    async def _stop_server(self):
        if self.process.returncode is not None:
            return
        self.process.terminate()
        await asyncio.wait_for(self.process.wait(), timeout=5)

    async def test_call_recovers_after_real_server_process_restart(self):
        first = await self.pool.call_tool(
            "restartable",
            self.params,
            "echo",
            {"value": "before"},
        )
        self.assertEqual(first.content[0].text, "before")

        await self._stop_server()
        self.process = await self._start_server()

        second = await self.pool.call_tool(
            "restartable",
            self.params,
            "echo",
            {"value": "after"},
        )
        self.assertEqual(second.content[0].text, "after")

    async def test_concurrent_streamable_http_responses_are_all_dispatched(self):
        calls = [
            asyncio.create_task(
                self.pool.call_tool(
                    "concurrent-responses",
                    self.params,
                    "delayed_echo",
                    {"value": str(index), "delay_seconds": 0.05},
                )
            )
            for index in range(64)
        ]
        results = await asyncio.wait_for(asyncio.gather(*calls), timeout=10)
        self.assertEqual(
            [result.content[0].text for result in results],
            [str(index) for index in range(64)],
        )

    async def test_sse_call_recovers_after_real_server_process_restart(self):
        await self._stop_server()
        self.transport = "sse"
        self.params = SseServerParameters(url=f"http://127.0.0.1:{self.port}/sse")
        self.process = await self._start_server()

        first = await self.pool.call_tool(
            "restartable-sse",
            self.params,
            "echo",
            {"value": "before"},
        )
        self.assertEqual(first.content[0].text, "before")

        await self._stop_server()
        self.process = await self._start_server()

        second = await self.pool.call_tool(
            "restartable-sse",
            self.params,
            "echo",
            {"value": "after"},
        )
        self.assertEqual(second.content[0].text, "after")


if __name__ == "__main__":
    unittest.main()
