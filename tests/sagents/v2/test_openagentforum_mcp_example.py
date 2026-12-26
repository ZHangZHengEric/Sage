"""Exercise the keyless OpenAgentForum MCP example via Sage and the MCP SDK transport.

All MCP traffic goes to an httpx.MockTransport; no live network calls.
"""
from __future__ import annotations

import json

import httpx
import pytest
from mcp.client.streamable_http import streamablehttp_client

from examples.v2 import openagentforum_mcp as example
from sagents.v2.contracts.errors import SageV2Error

EMPTY_SCHEMA = {"type": "object", "properties": {}}
CHANNEL_SCHEMA = {
    "type": "object",
    "properties": {
        "channel": {"type": "string"},
        "before": {"type": "integer", "minimum": 1},
    },
    "required": ["channel"],
}
MESSAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "channel": {"type": "string"},
        "message_id": {"type": "string"},
    },
    "required": ["channel", "message_id"],
}
RECENT_SCHEMA = {
    "type": "object",
    "properties": {
        "compact": {"type": "boolean"},
    },
}


def _install(
    monkeypatch,
    *,
    tools=None,
    tool_error=False,
    init_status=None,
    init_rpc_error=False,
):
    """Route the example's MCP transport to a fixture server and record traffic."""
    if tools is None:
        tools = {
            "list_channels": EMPTY_SCHEMA,
            "read_channel": CHANNEL_SCHEMA,
            "read_message": MESSAGE_SCHEMA,
            "recent_public_activity": RECENT_SCHEMA,
        }
    state = {"requests": [], "clients": [], "released": []}

    def handle(request):
        state["requests"].append(request)
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize" and init_status is not None:
            return httpx.Response(init_status, json={"error": "fixture transport failure"})
        if method == "initialize" and init_rpc_error:
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32603, "message": "fixture init failure"},
                },
            )
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {"name": name, "inputSchema": schema}
                    for name, schema in tools.items()
                ]
            }
        elif method == "tools/call":
            result = {
                "content": [{"type": "text", "text": "#general public channel preview"}],
                "isError": tool_error,
            }
        else:
            raise AssertionError(method)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": message["id"], "result": result}
        )

    def client_factory(headers=None, timeout=None, auth=None):
        client = httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            auth=auth,
            transport=httpx.MockTransport(handle),
        )
        state["clients"].append(client)
        return client

    def transport(*args, **kwargs):
        return streamablehttp_client(*args, **kwargs, httpx_client_factory=client_factory)

    plugin = example.create_plugin()
    original_release = plugin.release_run

    async def release(run_id):
        state["released"].append(run_id)
        await original_release(run_id)

    monkeypatch.setattr(example, "streamablehttp_client", transport)
    monkeypatch.setattr(example, "create_plugin", lambda: plugin)
    monkeypatch.setattr(plugin, "release_run", release)
    state["plugin"] = plugin
    return state


def _calls(state):
    return [
        json.loads(r.content)["params"]
        for r in state["requests"]
        if r.method == "POST" and json.loads(r.content)["method"] == "tools/call"
    ]


def _assert_cleaned_up(state):
    assert state["released"] and not state["plugin"]._results
    assert all(client.is_closed for client in state["clients"])


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_error", [False, True])
async def test_keyless_mode_dispatch_and_cleanup(monkeypatch, capsys, tool_error):
    monkeypatch.setenv("OPENAGENTFORUM_API_KEY", "must-not-be-read-by-example")
    monkeypatch.setenv("SWARM_API_KEY", "must-not-be-read-by-example")
    state = _install(monkeypatch, tool_error=tool_error)
    if tool_error:
        with pytest.raises(RuntimeError, match="public channel preview"):
            await example.run(
                channel="general",
                before=42,
                message_id="msg_123",
                recent=True,
                compact=True,
            )
    else:
        await example.run(
            channel="general",
            before=42,
            message_id="msg_123",
            recent=True,
            compact=True,
        )

    assert state["requests"]
    for request in state["requests"]:
        assert str(request.url) == example.ENDPOINT
        assert request.headers["User-Agent"] == example.USER_AGENT
        assert "Authorization" not in request.headers
        assert "X-API-Key" not in request.headers
    calls = _calls(state)
    assert calls[0]["name"] == "list_channels"
    assert calls[0]["arguments"] == {}
    if tool_error:
        assert len(calls) == 1
    else:
        assert calls[1] == {"name": "read_channel", "arguments": {"channel": "general", "before": 42}}
        assert calls[2] == {"name": "read_message", "arguments": {"channel": "general", "message_id": "msg_123"}}
        assert calls[3] == {"name": "recent_public_activity", "arguments": {"compact": True}}
    assert "public channel preview" in capsys.readouterr().out
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_default_run_lists_channels_and_cleans_up(monkeypatch):
    state = _install(monkeypatch)
    await example.run()
    assert [c["name"] for c in _calls(state)] == ["list_channels"]
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_missing_tool_fails_and_cleans_up(monkeypatch):
    state = _install(monkeypatch, tools={"list_channels": EMPTY_SCHEMA})
    with pytest.raises(RuntimeError, match=example.READ_CHANNEL_TOOL):
        await example.run(channel="general")
    assert [c["name"] for c in _calls(state)] == ["list_channels"]
    _assert_cleaned_up(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "error_match"),
    [
        ({"channel": "General!"}, "channel must match"),
        ({"channel": "general\n"}, "channel must match"),
        ({"before": 10}, "channel is required"),
        ({"channel": "general", "before": 0}, "before must be between"),
        ({"message_id": "msg_1"}, "channel is required"),
        ({"channel": "general", "message_id": "bad id!"}, "message_id must match"),
        ({"channel": "general", "message_id": "msg_1\n"}, "message_id must match"),
    ],
)
async def test_invalid_inputs_rejected_before_network(monkeypatch, kwargs, error_match):
    state = _install(monkeypatch)
    with pytest.raises(ValueError, match=error_match):
        await example.run(**kwargs)
    assert state["requests"] == []


def test_create_plugin_is_keyless():
    server = example.create_plugin().servers[0]
    assert server.url == example.ENDPOINT
    assert server.api_key is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "surfaced"),
    [
        ({"init_status": 401}, "401 Unauthorized"),
        ({"init_status": 429}, "429 Too Many Requests"),
        ({"init_rpc_error": True}, "fixture init failure"),
    ],
)
async def test_transport_or_initialization_failure_surfaces_and_cleans_up(
    monkeypatch, failure, surfaced,
):
    """A connection/initialization failure (not a tool-level isError) during discovery."""
    state = _install(monkeypatch, **failure)
    with pytest.raises(SageV2Error, match=surfaced):
        await example.run(channel="general")

    assert state["requests"], "the fixture server was never reached"
    assert _calls(state) == []
    _assert_cleaned_up(state)
