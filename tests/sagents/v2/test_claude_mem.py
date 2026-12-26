"""Hermetic tests for Sage v2's opt-in Claude-Mem plugin and MCP example."""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
from typing import Any
from uuid import uuid4

import httpx
import pytest
from mcp.client.streamable_http import streamablehttp_client

from examples.v2 import claude_mem_mcp as example
from sagents.v2.contracts.items import JsonBlock
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.tool import SideEffectLevel, ToolCall
from sagents.v2.tool.plugins import claude_mem as plugin_mod
from sagents.v2.tool.plugins.claude_mem import (
    HOSTED_MCP_URL,
    PINNED_STDIO_MCP,
    USER_AGENT,
    ClaudeMemClient,
    ClaudeMemConfig,
    ClaudeMemError,
    ClaudeMemToolPlugin,
    claude_mem_mcp_server_config,
    extract_observation_ids,
    redact_recursive,
    redact_sensitive_text,
    validate_worker_url,
)


class _MockWorkerState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.saved_payloads: list[dict[str, Any]] = []
        self.search_observations: list[dict[str, Any]] = []
        self.semantic_response: dict[str, Any] = {"context": "", "count": 0}
        self.timeline_text: str = ""
        self.batch_payload_mode: str = "dict"
        self.force_status: int | None = None
        self.force_redirect: bool = False
        self.force_oversized: bool = False


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _make_handler(state: _MockWorkerState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _record_and_read(self) -> dict[str, Any] | None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b""
            body = json.loads(raw.decode("utf-8")) if raw else None
            state.requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            return body

        def _send_json(self, code: int, payload: Any) -> None:
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _maybe_intercept(self) -> bool:
            if state.force_redirect:
                self.send_response(302)
                self.send_header("Location", "https://example.invalid/redirect")
                self.end_headers()
                return True
            if state.force_status is not None:
                self._send_json(state.force_status, {"error": "forced"})
                return True
            if state.force_oversized:
                blob = b'{"ok":true,"pad":"' + (b"a" * 4096) + b'"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return True
            return False

        def do_GET(self) -> None:
            self._record_and_read()
            if self._maybe_intercept():
                return
            if self.path == "/api/health":
                self._send_json(200, {"status": "ok", "worker": "mock"})
                return
            if self.path.startswith("/api/search"):
                self._send_json(
                    200,
                    {
                        "observations": state.search_observations,
                        "sessions": [
                            {"id": "s1", "project": "sage-proj"},
                            {"id": "s2", "project": "other-proj"},
                        ],
                        "prompts": [
                            {"id": "p1", "project": "sage-proj"},
                            {"id": "p2", "project": "other-proj"},
                        ],
                        "totalResults": len(state.search_observations),
                        "query": "architecture",
                    },
                )
                return
            if self.path.startswith("/api/timeline"):
                self._send_json(
                    200,
                    {"content": [{"type": "text", "text": state.timeline_text}]},
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            body = self._record_and_read()
            if self._maybe_intercept():
                return
            if self.path == "/api/context/semantic":
                self._send_json(200, state.semantic_response)
                return
            if self.path == "/api/observations/batch":
                items = [
                    {"id": 31, "project": "sage-proj", "text": "Use v2 ToolProvider contracts."},
                    {"id": 99, "project": "other-proj", "text": "Cross-project leak."},
                ]
                if state.batch_payload_mode == "list":
                    self._send_json(200, items)
                else:
                    self._send_json(200, {"observations": items})
                return
            if self.path == "/api/memory/save":
                assert isinstance(body, dict)
                state.saved_payloads.append(body)
                self._send_json(200, {"id": 88, "status": "saved"})
                return
            self._send_json(404, {"error": "not found"})

    return Handler


@pytest.fixture
def mock_worker():
    state = _MockWorkerState()
    server = _ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def _context() -> RequestContext:
    return RequestContext(
        actor=ActorRef(principal_id="sage-tester", principal_type=PrincipalType.USER)
    )


def _json_result(result) -> dict[str, Any]:
    assert result.error is None
    for block in result.content:
        if isinstance(block, JsonBlock) and isinstance(block.value, dict):
            return block.value
    raise AssertionError("expected JsonBlock result")


def test_url_and_project_fail_closed(mock_worker):
    base_url, state = mock_worker
    for bad_url in (
        "https://remote.example.com:37777",
        "http://user:pass@127.0.0.1:37777",
        "http://127.0.0.1:37777?token=x",
        "http://127.0.0.1:37777/sub",
    ):
        with pytest.raises(ClaudeMemError):
            validate_worker_url(bad_url)
    assert validate_worker_url("http://[::1]:37777/") == "http://[::1]:37777"
    assert (
        validate_worker_url("https://remote.example.com:37777", allow_remote=True)
        == "https://remote.example.com:37777"
    )

    client = ClaudeMemClient(base_url, token="sage-tok")
    for bad_project in ("", "   ", None):
        with pytest.raises(ClaudeMemError):
            client.search(project=bad_project)  # type: ignore[arg-type]
        with pytest.raises(ClaudeMemError):
            client.semantic_context(query="abc", project=bad_project)  # type: ignore[arg-type]
        with pytest.raises(ClaudeMemError):
            client.timeline(project=bad_project, anchor=1)  # type: ignore[arg-type]
        with pytest.raises(ClaudeMemError):
            client.observations_batch(ids=[1], project=bad_project)  # type: ignore[arg-type]
        with pytest.raises(ClaudeMemError):
            client.save_memory(text="note", project=bad_project)  # type: ignore[arg-type]
    assert state.requests == []


@pytest.mark.asyncio
async def test_plugin_catalog_headers_and_progressive_disclosure(mock_worker):
    base_url, state = mock_worker
    plugin = ClaudeMemToolPlugin(client=ClaudeMemClient(base_url, token="sage-tok"))
    run_id = str(uuid4())
    tools = {tool.name: tool for tool in await plugin.list_tools(run_id=run_id)}
    assert {
        "claude_mem_health",
        "claude_mem_search",
        "claude_mem_timeline",
        "claude_mem_observations",
        "claude_mem_recall",
        "claude_mem_save",
    }.issubset(tools)
    assert tools["claude_mem_recall"].side_effect_level == SideEffectLevel.READ
    assert tools["claude_mem_save"].side_effect_level == SideEffectLevel.WRITE
    assert tools["claude_mem_save"].requires_approval is True

    # Short semantic query (< 3) must skip /api/context/semantic
    assert plugin.client.semantic_context(query="ab", project="sage-proj")["skipped"] is True
    assert state.requests == []

    # Timeline anchor XOR query enforced
    with pytest.raises(ClaudeMemError):
        plugin.client.timeline(project="sage-proj")
    with pytest.raises(ClaudeMemError):
        plugin.client.timeline(project="sage-proj", anchor=31, query="architecture")
    assert state.requests == []

    # Health check exempt from token and emits User-Agent without browser headers
    health_res = await plugin.execute(
        ToolCall(
            tool_call_id=str(uuid4()),
            tool_name="claude_mem_health",
            arguments={},
            operation_id=str(uuid4()),
            idempotency_key=str(uuid4()),
            owner_run_id=run_id,
        ),
        _context(),
    )
    assert _json_result(health_res)["ok"] is True
    health_headers = state.requests[0]["headers"]
    assert health_headers["user-agent"] == USER_AGENT
    assert "x-claude-mem-token" not in health_headers
    assert "authorization" not in health_headers
    for browser_header in ("origin", "referer", "sec-fetch-site", "sec-fetch-mode"):
        assert browser_header not in health_headers

    # 3-step progressive recall with semantic fallback + list batch payload
    state.search_observations = []
    state.semantic_response = {
        "context": "## Relevant Past Work\n- #31 ToolProvider contract\n- #32 Follow-up",
        "count": 2,
    }
    state.timeline_text = "Chronology around #31 and #32"
    state.batch_payload_mode = "list"

    recall_res = await plugin.execute(
        ToolCall(
            tool_call_id=str(uuid4()),
            tool_name="claude_mem_recall",
            arguments={"query": "contract", "project": "sage-proj", "limit": 5},
            operation_id=str(uuid4()),
            idempotency_key=str(uuid4()),
            owner_run_id=run_id,
        ),
        _context(),
    )
    recall = _json_result(recall_res)
    assert recall["ok"] is True
    assert [o["id"] for o in recall["observations"]] == [31]
    assert [s["id"] for s in recall["index"]["sessions"]] == ["s1"]
    assert [p["id"] for p in recall["index"]["prompts"]] == ["p1"]
    assert state.requests[1]["headers"]["x-claude-mem-token"] == "sage-tok"
    assert state.requests[1]["headers"]["authorization"] == "Bearer sage-tok"
    assert state.requests[2]["path"] == "/api/context/semantic"
    assert "anchor=31" in state.requests[3]["path"]
    assert "query=" not in state.requests[3]["path"]
    assert state.requests[4]["path"] == "/api/observations/batch"
    assert state.requests[4]["body"]["countAccess"] is False

    await plugin.release_run(run_id)


@pytest.mark.asyncio
async def test_pre_save_redaction_and_empty_skip(mock_worker):
    base_url, state = mock_worker
    assert redact_sensitive_text("<pri<private>x</private>vate>leak</private>") == ""
    assert redact_sensitive_text("keep <PRIVATE>secret tail") == "keep "

    plugin = ClaudeMemToolPlugin(client=ClaudeMemClient(base_url))
    run_id = str(uuid4())

    skip_res = await plugin.execute(
        ToolCall(
            tool_call_id=str(uuid4()),
            tool_name="claude_mem_save",
            arguments={
                "text": "<private>outer <Private>inner</private> unclosed",
                "project": "sage-proj",
            },
            operation_id=str(uuid4()),
            idempotency_key=str(uuid4()),
            owner_run_id=run_id,
        ),
        _context(),
    )
    assert _json_result(skip_res)["skipped"] is True
    assert state.requests == []

    save_res = await plugin.execute(
        ToolCall(
            tool_call_id=str(uuid4()),
            tool_name="claude_mem_save",
            arguments={
                "text": "Keep decision <private>nested <Private>secret</private> tail_leak",
                "project": "sage-proj",
                "title": "ADR <private>gho_1234567890abcdef</private> #2",
                "metadata": {
                    "auth": "BEARER secretTokenValue123",
                    "k_<private>hiddenKey</private>": [
                        "ok",
                        {"api_key": "sk-ant-abcdefghijklmnop", "slack": "xoxb-1234567890-abcdef"},
                    ],
                    "pem": "-----BEGIN EC PRIVATE KEY-----\nabc\n-----END EC PRIVATE KEY-----",
                },
            },
            operation_id=str(uuid4()),
            idempotency_key=str(uuid4()),
            owner_run_id=run_id,
        ),
        _context(),
    )
    assert _json_result(save_res)["saved"] is True
    dumped = json.dumps(state.saved_payloads[0])
    for leak in (
        "secret",
        "tail_leak",
        "gho_1234567890abcdef",
        "secretTokenValue123",
        "hiddenKey",
        "sk-ant-abcdefghijklmnop",
        "xoxb-1234567890-abcdef",
        "BEGIN EC PRIVATE KEY",
    ):
        assert leak not in dumped
    assert state.saved_payloads[0]["text"] == "Keep decision"
    assert state.saved_payloads[0]["title"] == "ADR  #2"


@pytest.mark.asyncio
async def test_offline_redirect_oversized_and_example_worker(mock_worker):
    base_url, state = mock_worker
    state.search_observations = [{"id": 31, "project": "sage-proj", "title": "Contract"}]
    state.timeline_text = "Context around #31"
    out = await example.run_worker_recall(
        project="sage-proj", query="contract", worker_url=base_url, limit=5
    )
    assert out["offline"] is False
    assert [o["id"] for o in out["observations"]] == [31]

    dead = _ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    dead_port = dead.server_address[1]
    dead.server_close()
    offline_out = await example.run_worker_recall(
        project="sage-proj", query="contract", worker_url=f"http://127.0.0.1:{dead_port}"
    )
    assert offline_out["offline"] is True
    assert offline_out["observations"] == []

    client = ClaudeMemClient(base_url)
    state.force_redirect = True
    assert client.search(project="sage-proj", query="x")["ok"] is False
    state.force_redirect = False

    state.force_status = 503
    assert client.health()["ok"] is False
    state.force_status = None

    small = ClaudeMemClient(base_url, max_response_bytes=256)
    state.force_oversized = True
    assert small.health()["ok"] is False

    assert extract_observation_ids("Refs #31 and #32 and #31") == [31, 32]
    assert redact_recursive({"k": "v"})["k"] == "v"
    assert ClaudeMemConfig.from_env({"CLAUDE_MEM_URL": base_url}).base_url == base_url


@pytest.mark.asyncio
async def test_mcp_configs_and_hosted_streamable_http_transport(monkeypatch):
    stdio_cfg = claude_mem_mcp_server_config("stdio")
    assert stdio_cfg.protocol == "stdio"
    assert stdio_cfg.command == "npx"
    assert stdio_cfg.args == ("-y", "claude-mem@17.18.1", "mcp")
    assert PINNED_STDIO_MCP == "npx -y claude-mem@17.18.1 mcp"

    http_cfg = claude_mem_mcp_server_config("streamable_http")
    assert http_cfg.protocol == "streamable_http"
    assert http_cfg.url == HOSTED_MCP_URL
    assert http_cfg.api_key is None

    seen_requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "claude-mem", "version": "17.18.1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "search",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ]
            }
        else:
            raise AssertionError(method)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": message["id"], "result": result}
        )

    def client_factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            auth=auth,
            transport=httpx.MockTransport(handle),
        )

    def fake_transport(*args, **kwargs):
        return streamablehttp_client(*args, **kwargs, httpx_client_factory=client_factory)

    monkeypatch.setattr(plugin_mod, "streamablehttp_client", fake_transport)
    res = await example.run_mcp_discovery(transport="streamable_http")
    assert res["tools"] == ["mcp_claude_mem_search"]
    assert seen_requests
    for req in seen_requests:
        assert str(req.url) == HOSTED_MCP_URL
        assert req.headers["User-Agent"] == USER_AGENT
        assert "Origin" not in req.headers
        assert "Referer" not in req.headers
