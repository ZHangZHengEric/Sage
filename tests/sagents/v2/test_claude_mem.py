"""Offline loopback fixture tests for the read-only local Claude-Mem example."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from examples.v2 import claude_mem_mcp as example
from examples.v2.claude_mem_mcp import (
    USER_AGENT,
    LocalClaudeMemClient,
    LocalClaudeMemConfig,
    LocalClaudeMemError,
    extract_structural_ids,
    filter_records_by_project,
    run_local_recall,
)


class _MockWorkerState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.health_fail = False
        self.semantic_fail = False
        self.batch_fail = False
        self.timeline_fail = False
        self.timeline_error_payload = False
        self.timeline_unverified_only = False
        self.redirect_next = False
        self.truncate_next = False
        self.huge_int_next = False
        self.search_override: tuple[int, Any] | None = None
        self.batch_override: tuple[int, Any] | None = None
        self.health_override: tuple[int, Any] | None = None
        self.semantic_payload: Any = {
            "context": "**💬 User Prompt #12**\nPrompt mentioning #200\n- #17 Fix PR #79",
            "count": 1,
        }


def _start_mock_worker() -> tuple[http.server.ThreadingHTTPServer, str, _MockWorkerState]:
    state = _MockWorkerState()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _record(self, method: str, body: Any = None) -> tuple[str, dict[str, list[str]]]:
            parsed = urlsplit(self.path)
            self.server_version = "mock"
            state.requests.append(
                {
                    "method": method,
                    "path": parsed.path,
                    "query": parse_qs(parsed.query),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            return parsed.path, parse_qs(parsed.query)

        def do_DELETE(self) -> None:
            self._record("DELETE")
            self._send_json(405, {"error": "unexpected delete"})

        def do_GET(self) -> None:
            path, query = self._record("GET")
            if state.redirect_next:
                state.redirect_next = False
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/leak")
                self.end_headers()
                return
            if state.truncate_next:
                state.truncate_next = False
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "200")
                self.end_headers()
                self.wfile.write(b'{"ok":')
                self.wfile.flush()
                return
            if state.huge_int_next:
                state.huge_int_next = False
                raw = b'{"big": ' + (b"9" * 5000) + b"}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/health":
                if state.health_override is not None:
                    code, payload = state.health_override
                    self._send_json(code, payload)
                elif state.health_fail:
                    self._send_json(503, {"ok": False})
                else:
                    self._send_json(200, {"status": "ok", "version": "17.18.1"})
                return

            if path == "/api/search":
                if state.search_override is not None:
                    code, payload = state.search_override
                    self._send_json(code, payload)
                    return
                self._send_json(
                    200,
                    {
                        "observations": [
                            {"id": 17, "project": "sage-demo", "title": "Fix PR #79"},
                            {"id": 98, "project": "other-proj", "title": "Cross-project leak"},
                            {"id": 99, "project": None, "title": "Null project leak"},
                            {"id": 100, "title": "Missing project leak"},
                        ]
                    },
                )
                return

            if path == "/api/timeline":
                if state.timeline_fail:
                    self._send_json(503, {"error": "timeline unavailable"})
                    return
                if state.timeline_error_payload:
                    self._send_json(
                        200,
                        {
                            "isError": True,
                            "content": [{"type": "text", "text": "Observation #999 not found"}],
                        },
                    )
                    return
                if state.timeline_unverified_only:
                    self._send_json(
                        200,
                        {
                            "content": [
                                {"type": "text", "text": "Free-form timeline prose without IDs"}
                            ]
                        },
                    )
                    return
                self._send_json(
                    200,
                    {
                        "observations": [
                            {"id": 17, "project": "sage-demo", "title": "Fix PR #79"},
                            {"id": 98, "project": "other-proj", "title": "Leak"},
                        ],
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "**💬 User Prompt #12**\nPrompt mentioning #200\n"
                                    "- #18 Verified neighbor\n- #98 Cross-project ID"
                                ),
                            }
                        ],
                    },
                )
                return

            self._send_json(404, {"error": f"unexpected GET {path} {query}"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b""
            body = json.loads(raw_body.decode("utf-8")) if raw_body else None
            path, _ = self._record("POST", body)

            if path == "/api/context/semantic":
                if state.semantic_fail:
                    self._send_json(503, {"error": "semantic unavailable"})
                    return
                q = body.get("q") if isinstance(body, dict) else None
                if not isinstance(q, str) or len(q.strip()) < 20:
                    self._send_json(200, {"context": "", "count": 0})
                else:
                    self._send_json(200, state.semantic_payload)
                return

            if path == "/api/observations/batch":
                if state.batch_override is not None:
                    code, payload = state.batch_override
                    self._send_json(code, payload)
                    return
                if state.batch_fail:
                    self._send_json(503, {"error": "batch unavailable"})
                    return
                assert body["countAccess"] is False
                all_obs = {
                    "17": {
                        "id": 17,
                        "project": "sage-demo",
                        "title": "Fix PR #79",
                        "text": "Obs 17",
                    },
                    "18": {
                        "id": 18,
                        "project": "sage-demo",
                        "title": "Neighbor 18",
                        "text": "Obs 18",
                    },
                    "98": {"id": 98, "project": "other-proj", "title": "Leak 98", "text": "Leak"},
                    "99": {"id": 99, "project": None, "title": "Null 99", "text": "Null"},
                    "100": {"id": 100, "title": "Missing 100", "text": "Missing"},
                }
                req_ids = [str(i) for i in body.get("ids", [])]
                self._send_json(
                    200,
                    {"observations": [all_obs[i] for i in req_ids if i in all_obs]},
                )
                return

            self._send_json(404, {"error": f"unexpected POST {path}"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}", state


def test_loopback_only_blocks_remote_non_literal_paths_and_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")

    # Numeric loopback literals (IPv4, IPv6, IPv4-mapped IPv6) are accepted
    for good_url in (
        "http://127.0.0.1:37777",
        "http://127.0.0.1:37777/",
        "http://[::1]:37777",
        "http://[::ffff:127.0.0.1]:37777",
    ):
        cfg = LocalClaudeMemConfig(project="sage-demo", worker_url=good_url)
        assert cfg.worker_url == good_url.rstrip("/")

    # DNS names (including localhost), non-root paths, invalid ports, and remote hosts fail closed
    for bad_url in (
        "http://localhost:37777",
        "http://127.0.0.1:37777/proxy",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "http://[::1",
        "https://example.com:37777",
        "http://example.com:37777",
        "http://user:pass@127.0.0.1:37777",
        "http://127.0.0.1:37777?x=1",
        "http://127.0.0.1:37777\r\n",
        "ftp://127.0.0.1:37777",
    ):
        with pytest.raises(LocalClaudeMemError):
            LocalClaudeMemConfig(project="sage-demo", worker_url=bad_url)

    for bad_proj in ("", "   ", "sage\ndemo"):
        with pytest.raises(LocalClaudeMemError):
            LocalClaudeMemConfig(project=bad_proj)

    # Token is omitted from dataclass repr()
    tok_cfg = LocalClaudeMemConfig(project="sage-demo", token="fictional-secret-tok")
    assert "fictional-secret-tok" not in repr(tok_cfg)

    # Ambient CLAUDE_MEM_TOKEN is NOT sent automatically unless explicitly configured
    monkeypatch.setenv("CLAUDE_MEM_TOKEN", "ambient-should-not-send")
    server, base_url, state = _start_mock_worker()
    try:
        out = run_local_recall(project="sage-demo", query="architecture", worker_url=base_url)
        assert out["ok"] is True
        assert all("authorization" not in r["headers"] for r in state.requests)
        assert all("x-claude-mem-token" not in r["headers"] for r in state.requests)
        assert "X-Claude-Mem-Token" in " ".join(out["transmitted_fields"]["search"])
        assert out["transmitted_fields"]["health"] == []
    finally:
        server.shutdown()
        server.server_close()

    # Zero runtime plugin or write/delete APIs exist in the example client
    assert not hasattr(LocalClaudeMemClient, "save_memory")
    assert not hasattr(LocalClaudeMemClient, "delete_memory")
    plugin_path = Path(__file__).resolve().parents[3] / "sagents/v2/tool/plugins/claude_mem.py"
    assert not plugin_path.exists()


def test_provenance_filtering_structural_ids_and_routes() -> None:
    assert filter_records_by_project(
        [
            {"id": 1, "project": "sage-demo"},
            {"id": 2, "project": "other-proj"},
            {"id": 3, "project": None},
            {"id": 4},
        ],
        "sage-demo",
    ) == [{"id": 1, "project": "sage-demo"}]

    assert extract_structural_ids(
        "**💬 User Prompt #12**\nPrompt mentioning #200\n"
        "- #17 Fix PR #79\n| #18 | Title #99 |\nObservation #19"
    ) == ["17", "18", "19"]

    server, base_url, state = _start_mock_worker()
    try:
        client = LocalClaudeMemClient(
            LocalClaudeMemConfig(project="sage-demo", worker_url=base_url, token="tok-123")
        )

        # Full read-only progressive recall with project-locked provenance
        res = client.recall("architecture decision", limit=5)
        assert res.ok is True
        assert res.offline is False
        assert res.partial is False
        assert res.omitted_unverified == 4  # 3 from search + 1 from timeline
        assert [o["id"] for o in res.observations] == [17, 18]

        # Health never carries auth; all requests use clean User-Agent & zero browser headers
        health_req = state.requests[0]
        assert health_req["path"] == "/api/health"
        assert health_req["headers"]["user-agent"] == USER_AGENT
        assert "authorization" not in health_req["headers"]
        assert "x-claude-mem-token" not in health_req["headers"]
        for forbidden in ("origin", "referer", "sec-fetch-mode"):
            assert forbidden not in health_req["headers"]

        # Zero write/delete requests were ever sent
        assert all(
            r["path"] != "/api/memory/save" and r["method"] != "DELETE" for r in state.requests
        )

        # Short semantic query (< 20 chars) falls back to /api/search and discloses fallback
        before = len(state.requests)
        short_sem = client.recall("short query", use_semantic=True)
        assert short_sem.ok is True
        assert short_sem.fallback_used == "short_query_lexical"
        assert any(r["path"] == "/api/search" for r in state.requests[before:])
        assert not any(r["path"] == "/api/context/semantic" for r in state.requests[before:])

        # Long semantic query (>= 20 chars) falls back and discloses lexical fallback
        before_fail = len(state.requests)
        state.semantic_fail = True
        fail_sem = client.recall("architecture decision fallback", use_semantic=True)
        assert fail_sem.ok is True
        assert fail_sem.fallback_used == "semantic_to_lexical"
        assert any("semantic failed" in n and "lexical" in n for n in fail_sem.notes)
        assert [o["id"] for o in fail_sem.observations] == [17, 18]
        assert any(r["path"] == "/api/context/semantic" for r in state.requests[before_fail:])
        assert any(r["path"] == "/api/search" for r in state.requests[before_fail:])
        state.semantic_fail = False

        # Recognized empty result vs unverified omission
        state.semantic_payload = {"context": "", "count": 0}
        state.timeline_unverified_only = True
        empty_sem = client.recall("architecture decision empty query", use_semantic=True)
        assert empty_sem.ok is True
        assert empty_sem.observations == []
        assert empty_sem.omitted_unverified == 0
        state.timeline_unverified_only = False
        state.semantic_payload = {
            "context": "**💬 User Prompt #12**\nPrompt mentioning #200\n- #17 Fix PR #79",
            "count": 1,
        }

        # 1. Explicit anchor: batch returns same-project WRONG ID 42 for requested anchor 98
        before_wrong_anchor = len(state.requests)
        state.batch_override = (
            200,
            {"observations": [{"id": 42, "project": "sage-demo", "title": "Wrong ID"}]},
        )
        wrong_anchor = client.recall("architecture", anchor="98")
        assert wrong_anchor.ok is False
        assert wrong_anchor.observations == []
        assert not any(r["path"] == "/api/timeline" for r in state.requests[before_wrong_anchor:])
        assert any("anchor" in e for e in wrong_anchor.errors)

        # Missing "id" key in explicit-anchor batch row must not raise KeyError
        state.batch_override = (
            200,
            {"observations": [{"project": "sage-demo", "title": "Missing ID key"}]},
        )
        missing_id_anchor = client.recall("architecture", anchor="98")
        assert missing_id_anchor.ok is False
        assert missing_id_anchor.observations == []
        state.batch_override = None

        # 2. Normal request for 17 when batch returns requested 17 PLUS unsolicited 42:
        #    unsolicited 42 is excluded and partial/error status is preserved
        state.batch_override = (
            200,
            {
                "observations": [
                    {"id": 17, "project": "sage-demo", "title": "Fix PR #79"},
                    {"id": 42, "project": "sage-demo", "title": "Unsolicited 42"},
                ]
            },
        )
        unsolicited_res = client.recall("architecture")
        assert unsolicited_res.ok is False
        assert unsolicited_res.partial is True
        assert [o["id"] for o in unsolicited_res.observations] == [17]
        assert any("unsolicited" in e and "42" in e for e in unsolicited_res.errors)

        # Ambiguous duplicate rows for the same ID in batch are rejected
        state.batch_override = (
            200,
            {
                "observations": [
                    {"id": 17, "project": "sage-demo", "title": "Dup A"},
                    {"id": 17, "project": "sage-demo", "title": "Dup B"},
                ]
            },
        )
        dup_res = client.recall("architecture")
        assert dup_res.ok is False
        assert dup_res.observations == []
        state.batch_override = None

        # 3. Semantic text candidate #98 MUST be verified by batch BEFORE calling /api/timeline
        before_sem_98 = len(state.requests)
        state.semantic_payload = {"context": "- #98 Candidate from other project", "count": 1}
        sem_98_res = client.recall("architecture decision verify semantic", use_semantic=True)
        assert sem_98_res.ok is False
        assert sem_98_res.observations == []
        assert not any(
            r["path"] == "/api/timeline" and r["query"].get("anchor") == ["98"]
            for r in state.requests[before_sem_98:]
        )
        state.semantic_payload = {
            "context": "**💬 User Prompt #12**\nPrompt mentioning #200\n- #17 Fix PR #79",
            "count": 1,
        }

        # Response contract: 200 isError: true and malformed payloads fail on ALL routes
        state.health_override = (200, {"isError": True, "error": "worker unhealthy"})
        assert client.health().ok is False
        state.health_override = (200, ["not", "a", "dict"])
        assert client.health().ok is False
        state.health_override = None

        state.search_override = (200, {"isError": True, "error": "bad search"})
        s_err_out, _ = client.search("test")
        assert s_err_out.ok is False
        state.search_override = (200, {"unexpected": "shape"})
        s_bad_out, _ = client.search("test")
        assert s_bad_out.ok is False
        state.search_override = None

        state.semantic_payload = {"isError": True, "error": "bad semantic"}
        sem_err_res = client.recall("architecture decision bad semantic", use_semantic=True)
        assert sem_err_res.fallback_used == "semantic_to_lexical"
        assert any("bad semantic" in n for n in sem_err_res.notes)
        state.semantic_payload = {"unexpected": "shape"}
        sem_mal_res = client.recall("architecture decision bad shape", use_semantic=True)
        assert sem_mal_res.fallback_used == "semantic_to_lexical"
        state.semantic_payload = {
            "context": "**💬 User Prompt #12**\nPrompt mentioning #200\n- #17 Fix PR #79",
            "count": 1,
        }

        state.batch_override = (200, {"isError": True, "error": "bad batch"})
        b_err_out, _ = client.get_observations_batch(["17"])
        assert b_err_out.ok is False
        state.batch_override = (200, {"unexpected": "shape"})
        b_bad_out, _ = client.get_observations_batch(["17"])
        assert b_bad_out.ok is False
        state.batch_override = None

        # Timeline isError: true fails closed and never parses #999
        state.timeline_error_payload = True
        tl_err, tl_items, tl_cands = client.timeline(query="missing")
        assert tl_err.ok is False
        assert tl_items == [] and tl_cands == []
        state.timeline_error_payload = False

        # Partial failure (search succeeds, batch fails) reports partial=True, ok=False
        state.batch_fail = True
        partial_res = client.recall("architecture")
        assert partial_res.ok is False
        assert partial_res.partial is True
        assert any("batch" in e for e in partial_res.errors)
        state.batch_fail = False

        # Redirect, truncated Content-Length, and >4300-digit integer JSON fail safely
        state.redirect_next = True
        assert client.health().ok is False

        state.truncate_next = True
        trunc_out = client.health()
        assert trunc_out.ok is False and trunc_out.offline is True

        state.huge_int_next = True
        if hasattr(sys, "set_int_max_str_digits") and hasattr(sys, "get_int_max_str_digits"):
            prev = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(4300)
                assert client.health().ok is False
            finally:
                sys.set_int_max_str_digits(prev)
    finally:
        server.shutdown()
        server.server_close()


def test_cli_demo_and_offline_degradation() -> None:
    server, base_url, _ = _start_mock_worker()
    try:
        out = run_local_recall(project="sage-demo", query="architecture", worker_url=base_url)
        assert out["mode"] == "local_loopback_readonly"
        assert out["ok"] is True
        assert [o["id"] for o in out["observations"]] == [17, 18]

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "examples.v2.claude_mem_mcp",
                "--project",
                "sage-demo",
                "--query",
                "architecture",
                "--worker-url",
                base_url,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        cli_json = json.loads(proc.stdout)
        assert cli_json["ok"] is True
        assert [o["id"] for o in cli_json["observations"]] == [17, 18]
    finally:
        server.shutdown()
        server.server_close()

    offline = example.run_local_recall(
        project="sage-demo",
        query="architecture",
        worker_url="http://127.0.0.1:1",
    )
    assert offline["ok"] is False
    assert offline["offline"] is True
    assert offline["observations"] == []
