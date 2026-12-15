"""Exercise the TinyFish MCP example through the real Sage bridge and MCP SDK transport.

All MCP traffic goes to an httpx.MockTransport; no live network calls.
"""
from __future__ import annotations

import json

import httpx
import pytest
from mcp.client.streamable_http import streamablehttp_client

from examples.v2 import tinyfish_mcp as example
from sagents.v2.contracts.errors import SageV2Error

SECRET = "sk-tinyfish-test-secret-value"
TOP_URL = "https://docs.python.org/3/library/asyncio-task.html"
SEARCH_SCHEMA = {"type": "object", "required": ["query"],
                 "properties": {"query": {"type": "string"},
                                "include_domains": {"type": "string"}}}
FETCH_SCHEMA = {"type": "object", "required": ["urls"],
                "properties": {"urls": {"type": "array", "items": {"type": "string"}},
                               "format": {"type": "string"}}}
# The server also lists agent and browser tools; the example must never call them.
DEFAULT_TOOLS = {
    "search": SEARCH_SCHEMA,
    "fetch_content": FETCH_SCHEMA,
    "run_web_automation": {"type": "object", "properties": {"url": {"type": "string"}}},
    "create_browser_session": {"type": "object", "properties": {}},
}
SEARCH_HITS = {"query": example.QUERY, "results": [
    {"position": 1, "title": "Coroutines and Tasks", "url": TOP_URL,
     "snippet": "asyncio.TaskGroup", "site_name": "docs.python.org"},
    {"position": 2, "title": "asyncio", "url": "https://docs.python.org/3/library/asyncio.html",
     "snippet": "asyncio", "site_name": "docs.python.org"},
]}
SEARCH_EMPTY = {"query": example.QUERY, "results": []}
FETCHED = {"results": [{"url": TOP_URL, "final_url": TOP_URL, "title": "Coroutines and Tasks",
                        "text": "# Coroutines and Tasks\nTask groups combine a task creation API."}],
           "errors": []}
FETCH_URL_ERROR = {"results": [], "errors": [{"url": TOP_URL, "error": "bot_blocked"}]}


def _text(value):
    return {"content": [{"type": "text", "text": json.dumps(value)}], "isError": False}


def _tool_error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _install(monkeypatch, *, tools=None, search=None, fetch=None, init_status=None):
    """Route the example's MCP transport to a fixture server and record traffic."""
    tools = DEFAULT_TOOLS if tools is None else tools
    replies = {"search": search or _text(SEARCH_HITS), "fetch_content": fetch or _text(FETCHED)}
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
            return httpx.Response(init_status, json={"error": {"code": "FIXTURE"}})
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "inputSchema": schema}
                                for name, schema in tools.items()]}
        elif method == "tools/call":
            result = replies[message["params"]["name"]]
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    def client_factory(headers=None, timeout=None, auth=None):
        client = httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth,
                                   transport=httpx.MockTransport(handle))
        state["clients"].append(client)
        return client

    def transport(*args, **kwargs):
        return streamablehttp_client(*args, **kwargs, httpx_client_factory=client_factory)

    plugin = example.create_plugin(SECRET)
    original_release = plugin.release_run

    async def release(run_id):
        state["released"].append(run_id)
        await original_release(run_id)

    monkeypatch.setattr(example, "streamablehttp_client", transport)
    monkeypatch.setattr(example, "create_plugin", lambda api_key: plugin)
    monkeypatch.setattr(plugin, "release_run", release)
    state["plugin"] = plugin
    return state


def _messages(state, method):
    return [json.loads(r.content)["params"] for r in state["requests"]
            if r.method == "POST" and json.loads(r.content).get("method") == method]


def _called(state):
    return [call["name"] for call in _messages(state, "tools/call")]


def _assert_cleaned_up(state):
    assert state["released"] and not state["plugin"]._results
    assert all(client.is_closed for client in state["clients"])


def _assert_no_secret(capsys, *texts):
    captured = capsys.readouterr()
    for text in (captured.out, captured.err, *texts):
        assert SECRET not in text


@pytest.mark.asyncio
async def test_search_hit_becomes_fetch_and_sends_key_and_client_name(monkeypatch, capsys):
    state = _install(monkeypatch)
    page = await example.run(SECRET)

    assert page["final_url"] == TOP_URL
    assert state["requests"]
    for request in state["requests"]:
        assert str(request.url) == example.ENDPOINT
        assert request.headers["X-API-Key"] == SECRET
        assert request.headers["X-TF-Client-Name"] == "sage"
        assert request.headers["User-Agent"] == example.USER_AGENT
        assert "Authorization" not in request.headers
    assert _messages(state, "initialize")[0]["clientInfo"]["name"] == "sage"
    calls = _messages(state, "tools/call")
    assert [c["name"] for c in calls] == ["search", "fetch_content"]
    assert calls[0]["arguments"] == {"query": example.QUERY,
                                     "include_domains": example.INCLUDE_DOMAINS}
    assert calls[1]["arguments"] == {"urls": [TOP_URL], "format": "markdown"}
    out = capsys.readouterr().out
    assert f"top hit {TOP_URL}" in out
    assert "Task groups combine" in out
    assert SECRET not in out
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_empty_search_results_do_not_fetch(monkeypatch, capsys):
    state = _install(monkeypatch, search=_text(SEARCH_EMPTY))
    assert await example.run(SECRET) is None
    assert _called(state) == ["search"]
    assert "no results, so nothing is fetched" in capsys.readouterr().out
    _assert_cleaned_up(state)


OUT_OF_SCOPE = [
    "http://docs.python.org/3/library/asyncio-task.html",
    "https://docs.python.org.example.com/3/library/asyncio-task.html",
    "https://discuss.python.org/t/taskgroup/1",
    "https://user@docs.python.org/3/library/asyncio-task.html",
    "https://docs.python.org:8443/3/library/asyncio-task.html",
    "https://[docs.python.org/3/",
    "ftp://docs.python.org/3/",
]


def _hits(*urls):
    return _text({"results": [{"title": "t", "url": url} for url in urls]})


@pytest.mark.parametrize("url", OUT_OF_SCOPE)
def test_out_of_scope_urls_are_rejected(url):
    assert not example.in_scope(url)


def test_exact_host_over_https_is_accepted():
    assert example.in_scope(TOP_URL)
    assert example.in_scope("https://docs.python.org:443/3/")


@pytest.mark.asyncio
async def test_out_of_scope_hits_are_skipped_before_the_valid_one(monkeypatch):
    state = _install(monkeypatch, search=_hits(*OUT_OF_SCOPE, TOP_URL))
    page = await example.run(SECRET)
    assert page["final_url"] == TOP_URL
    calls = _messages(state, "tools/call")
    assert [c["name"] for c in calls] == ["search", "fetch_content"]
    assert calls[1]["arguments"]["urls"] == [TOP_URL]
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_no_hit_on_the_allowed_host_does_not_fetch(monkeypatch, capsys):
    state = _install(monkeypatch, search=_hits(*OUT_OF_SCOPE))
    assert await example.run(SECRET) is None
    assert _called(state) == ["search"]
    out = capsys.readouterr().out
    assert "no result on https://docs.python.org, so nothing is fetched" in out
    for url in OUT_OF_SCOPE:
        assert url not in out
    _assert_cleaned_up(state)


def _page(**fields):
    page = {"url": TOP_URL, "final_url": TOP_URL, "title": "Coroutines and Tasks", **fields}
    return _text({"results": [{k: v for k, v in page.items() if v is not ...}], "errors": []})


@pytest.mark.asyncio
@pytest.mark.parametrize(("fetch", "match"), [
    (_tool_error("FETCH_FAILED fixture"), "fetch_content failed: FETCH_FAILED fixture"),
    (_text(FETCH_URL_ERROR), f"fetch_content could not read {TOP_URL}$"),
    (_text({"results": [], "errors": []}), "returned no page"),
    ({"content": [{"type": "text", "text": "not json"}], "isError": False}, "not a JSON object"),
    (_page(text=...), "returned no page text"),
    (_page(text=""), "returned no page text"),
    (_page(text="  \n\t "), "returned no page text"),
    (_page(text=42), "returned no page text"),
])
async def test_fetch_failure_raises_without_the_key(monkeypatch, capsys, fetch, match):
    state = _install(monkeypatch, fetch=fetch)
    with pytest.raises(RuntimeError, match=match) as excinfo:
        await example.run(SECRET)
    assert _called(state) == ["search", "fetch_content"]
    assert "bot_blocked" not in str(excinfo.value)
    _assert_no_secret(capsys, str(excinfo.value), repr(excinfo.value))
    _assert_cleaned_up(state)


RAW = "raw-provider-data-marker"


@pytest.mark.asyncio
@pytest.mark.parametrize(("search", "fetch"), [
    (_text({"results": RAW}), None),
    (_text({"results": [RAW]}), None),
    (_text({"results": [{"url": TOP_URL}, RAW]}), None),
    (None, _text({"results": [], "errors": [RAW]})),
    (None, _text({"results": [], "errors": RAW})),
    (None, _text({"results": [RAW], "errors": []})),
    (None, _text({"results": {"text": RAW}, "errors": []})),
])
async def test_malformed_entries_give_one_safe_message(monkeypatch, capsys, search, fetch):
    state = _install(monkeypatch, search=search, fetch=fetch)
    with pytest.raises(RuntimeError) as excinfo:
        await example.run(SECRET)
    assert str(excinfo.value) == example.MALFORMED_REPLY
    captured = capsys.readouterr()
    for text in (captured.out, captured.err, str(excinfo.value), repr(excinfo.value)):
        assert RAW not in text and SECRET not in text
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_search_tool_error_stops_before_fetch(monkeypatch, capsys):
    state = _install(monkeypatch, search=_tool_error("INVALID_INPUT fixture"))
    with pytest.raises(RuntimeError, match="search failed") as excinfo:
        await example.run(SECRET)
    assert _called(state) == ["search"]
    _assert_no_secret(capsys, str(excinfo.value))
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_missing_tool_fails_before_any_call(monkeypatch):
    state = _install(monkeypatch, tools={"search": SEARCH_SCHEMA})
    with pytest.raises(RuntimeError, match=example.FETCH_TOOL):
        await example.run(SECRET)
    assert _called(state) == []
    _assert_cleaned_up(state)


@pytest.mark.asyncio
async def test_missing_key_makes_no_request(monkeypatch):
    state = _install(monkeypatch)
    with pytest.raises(RuntimeError, match="Set TINYFISH_API_KEY"):
        await example.run(None)
    assert state["requests"] == [] and state["clients"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "surfaced"), [
    (401, "401 Unauthorized"), (402, "402 Payment Required"), (429, "429 Too Many Requests"),
])
async def test_initialization_failure_surfaces_without_the_key(monkeypatch, capsys, status, surfaced):
    state = _install(monkeypatch, init_status=status)
    with pytest.raises(SageV2Error, match=surfaced) as excinfo:
        await example.run(SECRET)
    assert state["requests"], "the fixture server was never reached"
    assert _called(state) == []
    _assert_no_secret(capsys, str(excinfo.value), repr(excinfo.value))
    _assert_cleaned_up(state)


def test_hint_names_the_next_step():
    assert example.hint("401 Unauthorized").endswith("Check TINYFISH_API_KEY.")
    assert example.hint("402 Payment Required").endswith("Check the TinyFish account.")
    assert example.hint("429 Too Many Requests").endswith("Retry later.")
    assert example.hint("other") == "other"


def test_main_exits_with_message_and_no_traceback(monkeypatch):
    monkeypatch.delenv("TINYFISH_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="Set TINYFISH_API_KEY"):
        example.main()


def test_config_never_shows_the_key():
    server = example.create_plugin(SECRET).servers[0]
    assert server.url == example.ENDPOINT
    assert SECRET not in repr(server)
    assert SECRET not in server.model_dump_json()
