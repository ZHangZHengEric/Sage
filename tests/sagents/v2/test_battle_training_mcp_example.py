"""Exercise the battle.training MCP example through the real Sage bridge and MCP SDK transport.

All MCP traffic goes to an httpx.MockTransport; no live network calls.
"""
from __future__ import annotations

import json

import httpx
import pytest
from mcp.client.streamable_http import streamablehttp_client

from examples.v2 import battle_training_mcp as example
from sagents.v2.contracts.errors import SageV2Error

SECRET = "bt-test-secret-value"
EMPTY_SCHEMA = {"type": "object", "properties": {}}
MATCHES_SCHEMA = {
    "type": "object",
    "properties": {
        "bot": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
}


def _install(
    monkeypatch,
    plugin_kwargs,
    *,
    tools=None,
    tool_error=False,
    init_status=None,
    init_rpc_error=False,
):
    """Route the example's MCP transport to a fixture server and record traffic."""
    if tools is None:
        tools = {
            "list_ladders": EMPTY_SCHEMA,
            "get_ladder": EMPTY_SCHEMA,
            "list_matches": MATCHES_SCHEMA,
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
                "content": [{"type": "text", "text": "house-starter ladder snapshot"}],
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

    plugin = example.create_plugin(**plugin_kwargs)
    original_release = plugin.release_run

    async def release(run_id):
        state["released"].append(run_id)
        await original_release(run_id)

    monkeypatch.setattr(example, "streamablehttp_client", transport)
    monkeypatch.setattr(example, "create_plugin", lambda api_key=None: plugin)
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
    monkeypatch.setenv("BATTLE_TRAINING_API_KEY", "must-not-be-read-by-run")
    state = _install(monkeypatch, {}, tool_error=tool_error)
    if tool_error:
        with pytest.raises(RuntimeError, match="ladder snapshot"):
            await example.run(bot="house-starter", limit=5)
    else:
        await example.run(bot="house-starter", limit=5)

    for request in state["requests"]:
        assert str(request.url) == example.ENDPOINT
        assert request.headers["User-Agent"] == example.USER_AGENT
        assert "Authorization" not in request.headers
        assert "X-API-Key" not in request.headers
    calls = _calls(state)
    assert calls[0]["name"] == "list_ladders"
    assert calls[0]["arguments"] == {}
    if tool_error:
        assert len(calls) == 1
    else:
        assert calls[1]["name"] == "get_ladder"
        assert calls[1]["arguments"] == {}
        assert calls[2]["name"] == "list_matches"
        assert calls[2]["arguments"] == {"bot": "house-starter", "limit": 5}
    assert "ladder snapshot" in capsys.readouterr().out
    _assert_cleaned_up(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_error", [False, True])
async def test_keyed_mode_sends_bearer_and_keeps_secret_out_of_output(
    monkeypatch, capsys, tool_error,
):
    state = _install(monkeypatch, {"api_key": SECRET}, tool_error=tool_error)
    assert state["plugin"].servers[0].url == example.ENDPOINT
    error = None
    try:
        await example.run(api_key=SECRET)
    except RuntimeError as exc:
        error = str(exc)
    assert (error is not None) == tool_error

    assert state["requests"]
    for request in state["requests"]:
        assert str(request.url) == example.ENDPOINT
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        assert "X-API-Key" not in request.headers
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert SECRET not in (error or "")
    assert SECRET not in repr(state["plugin"].servers[0])
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_missing_tool_fails_and_cleans_up(monkeypatch):
    state = _install(monkeypatch, {}, tools={"list_ladders": EMPTY_SCHEMA})
    with pytest.raises(RuntimeError, match=example.LADDER_TOOL):
        await example.run()
    assert [c["name"] for c in _calls(state)] == ["list_ladders"]
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_invalid_limit_rejected_before_network(monkeypatch):
    state = _install(monkeypatch, {})
    with pytest.raises(ValueError, match="between 1 and 200"):
        await example.run(limit=0)
    assert state["requests"] == []


def test_create_plugin_redacts_optional_key():
    assert example.create_plugin().servers[0].url == example.ENDPOINT
    assert example.create_plugin().servers[0].api_key is None
    keyed = example.create_plugin(SECRET).servers[0]
    assert keyed.url == example.ENDPOINT
    assert SECRET not in keyed.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_kwargs", [{}, {"api_key": SECRET}])
@pytest.mark.parametrize(
    ("failure", "surfaced"),
    [
        ({"init_status": 401}, "401 Unauthorized"),
        ({"init_status": 429}, "429 Too Many Requests"),
        ({"init_rpc_error": True}, "fixture init failure"),
    ],
)
async def test_transport_or_initialization_failure_surfaces_and_cleans_up(
    monkeypatch, capsys, plugin_kwargs, failure, surfaced,
):
    """A connection/initialization failure (not a tool-level isError) during discovery."""
    state = _install(monkeypatch, plugin_kwargs, **failure)
    with pytest.raises(SageV2Error, match=surfaced) as excinfo:
        await example.run(
            bot="house-starter",
            limit=5,
            api_key=plugin_kwargs.get("api_key"),
        )

    assert state["requests"], "the fixture server was never reached"
    assert _calls(state) == []
    _assert_cleaned_up(state)
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert SECRET not in repr(excinfo.value)
