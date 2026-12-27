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
        self.raw_next: Any = None
        self.semantic_raw_fn: Any = None
        self.search_override: tuple[int, Any] | None = None
        self.timeline_override: tuple[int, Any] | None = None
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
            if state.raw_next is not None:
                raw_fn = state.raw_next
                state.raw_next = None
                raw_fn(self)
                return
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
                if state.timeline_override is not None:
                    code, payload = state.timeline_override
                    self._send_json(code, payload)
                    return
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
            if state.raw_next is not None:
                raw_fn = state.raw_next
                state.raw_next = None
                raw_fn(self)
                return

            if path == "/api/context/semantic":
                if state.semantic_raw_fn is not None:
                    raw_fn = state.semantic_raw_fn
                    state.semantic_raw_fn = None
                    raw_fn(self)
                    return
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

        # Recognized empty result vs unverified semantic/timeline omission
        state.semantic_payload = {"context": "", "count": 0}
        state.timeline_unverified_only = True
        empty_sem = client.recall("architecture decision empty query", use_semantic=True)
        assert empty_sem.ok is True
        assert empty_sem.partial is False
        assert empty_sem.observations == []
        assert empty_sem.omitted_unverified == 1
        assert any("timeline omitted" in n and "unverified prose" in n for n in empty_sem.notes)
        assert all("Free-form timeline prose" not in n for n in empty_sem.notes)

        state.semantic_payload = {"context": "unverified text with no record ID", "count": 1}
        unverified_sem = client.recall("architecture decision unverified sem", use_semantic=True)
        assert unverified_sem.ok is True
        assert unverified_sem.partial is False
        assert unverified_sem.observations == []
        assert unverified_sem.omitted_unverified == 2
        assert any("semantic omitted" in n for n in unverified_sem.notes)
        assert all("unverified text with no record ID" not in n for n in unverified_sem.notes)
        state.timeline_unverified_only = False

        # Confirmed empty semantic + empty timeline yields omitted_unverified == 0
        state.semantic_payload = {"context": "", "count": 0}
        confirmed_empty_sem = client.semantic_search("architecture decision confirmed empty")
        assert confirmed_empty_sem[0].ok is True
        assert confirmed_empty_sem[0].unverified_text_count == 0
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

        # Response contract: 200 isError: true, empty/unconfirmed health {}, and malformed payloads
        state.health_override = (200, {"isError": True, "error": "worker unhealthy"})
        assert client.health().ok is False
        state.health_override = (200, {})
        assert client.health().ok is False
        state.health_override = (200, {"unexpected": "shape"})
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
        # Malformed search entries [null, "invalid", 42] and missing-ID row are omitted & counted
        state.timeline_override = (200, {"observations": [], "content": []})
        state.search_override = (200, {"observations": []})
        confirmed_empty = client.recall("architecture")
        assert confirmed_empty.ok is True
        assert confirmed_empty.observations == []
        assert confirmed_empty.omitted_unverified == 0
        assert confirmed_empty.notes == []

        state.search_override = (
            200,
            {"observations": [None, "invalid", 42, {"project": "sage-demo", "title": "No ID"}]},
        )
        malformed_search_res = client.recall("architecture")
        assert malformed_search_res.ok is True
        assert malformed_search_res.observations == []
        assert malformed_search_res.omitted_unverified == 4
        assert any("malformed or missing-id" in n for n in malformed_search_res.notes)
        state.search_override = None
        state.timeline_override = None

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

        # Partial failure (search succeeds, batch fails) reports partial=True, ok=False,
        # and still rejects/counts same-project search rows lacking a valid ID
        state.search_override = (
            200,
            {
                "observations": [
                    {"id": 17, "project": "sage-demo", "title": "Fix PR #79"},
                    {"id": None, "project": "sage-demo", "title": "Missing ID row"},
                ]
            },
        )
        state.batch_fail = True
        partial_res = client.recall("architecture")
        assert partial_res.ok is False
        assert partial_res.partial is True
        assert [o["id"] for o in partial_res.observations] == [17]
        assert partial_res.omitted_unverified == 1
        assert any("malformed or missing-id" in n for n in partial_res.notes)
        assert any("batch" in e for e in partial_res.errors)
        state.batch_fail = False
        state.search_override = None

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


def test_r2_semantic_refusals_anchor_validation_and_framing() -> None:
    server, base_url, state = _start_mock_worker()
    try:
        client = LocalClaudeMemClient(
            LocalClaudeMemConfig(project="sage-demo", worker_url=base_url, token="tok-123")
        )

        # 1. semantic_search() & recall(use_semantic=True) MUST NOT fall back to /api/search
        #    on 302 redirect, >1 MiB response, invalid/duplicate Content-Length, or invalid JSON.
        def _semantic_302(handler: http.server.BaseHTTPRequestHandler) -> None:
            handler.send_response(302)
            handler.send_header("Location", "http://127.0.0.1:1/leak")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        state.raw_next = _semantic_302
        before = len(state.requests)
        sem_302_out, sem_302_items, sem_302_ids, sem_302_fb = client.semantic_search(
            "architecture decision redirect check"
        )
        assert sem_302_out.ok is False
        assert sem_302_out.refusal_code == "redirect_blocked"
        assert sem_302_items == [] and sem_302_ids == [] and sem_302_fb is None
        assert [r["path"] for r in state.requests[before:]] == ["/api/context/semantic"]

        # Via recall(use_semantic=True) as well: zero fallback to /api/search
        state.requests.clear()
        state.semantic_raw_fn = _semantic_302
        rec_302 = client.recall("architecture decision redirect recall", use_semantic=True)
        assert rec_302.ok is False
        assert rec_302.fallback_used is None
        assert [r["path"] for r in state.requests] == ["/api/health", "/api/context/semantic"]

        def _semantic_oversize_body(handler: http.server.BaseHTTPRequestHandler) -> None:
            big = b'{"context":"' + (b"x" * (1024 * 1024 + 64)) + b'"}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(big)))
            handler.end_headers()
            handler.wfile.write(big)

        state.requests.clear()
        state.semantic_raw_fn = _semantic_oversize_body
        rec_big = client.recall("architecture decision oversize recall", use_semantic=True)
        assert rec_big.ok is False
        assert rec_big.fallback_used is None
        assert [r["path"] for r in state.requests] == ["/api/health", "/api/context/semantic"]

        state.raw_next = _semantic_oversize_body
        before_big = len(state.requests)
        big_out, big_items, big_ids, big_fb = client.semantic_search(
            "architecture decision oversize payload"
        )
        assert big_out.ok is False
        assert big_out.refusal_code == "response_too_large"
        assert big_items == [] and big_ids == [] and big_fb is None
        assert [r["path"] for r in state.requests[before_big:]] == ["/api/context/semantic"]

        def _semantic_stream_oversize(handler: http.server.BaseHTTPRequestHandler) -> None:
            big = b'{"context":"' + (b"y" * (1024 * 1024 + 64)) + b'"}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.end_headers()
            handler.wfile.write(big)
            handler.close_connection = True

        state.raw_next = _semantic_stream_oversize
        before_stream = len(state.requests)
        stream_out, _, _, stream_fb = client.semantic_search(
            "architecture decision streamed oversize"
        )
        assert stream_out.ok is False
        assert stream_out.refusal_code == "response_too_large"
        assert stream_fb is None
        assert [r["path"] for r in state.requests[before_stream:]] == ["/api/context/semantic"]

        # recall() with redirect_next-style refusal on semantic must also not fall back
        def _semantic_huge_int(handler: http.server.BaseHTTPRequestHandler) -> None:
            raw = b'{"big": ' + (b"9" * 5000) + b"}"
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        state.raw_next = _semantic_huge_int
        before_int = len(state.requests)
        int_out, _, _, int_fb = client.semantic_search(
            "architecture decision huge int refusal"
        )
        assert int_out.ok is False
        assert int_out.refusal_code == "invalid_json"
        assert int_fb is None
        assert [r["path"] for r in state.requests[before_int:]] == ["/api/context/semantic"]

        # 2. timeline() and recall(anchor=...) reject bool, int <= 0, and non-positive strings
        before_tl = len(state.requests)
        for bad_anchor in (0, -1, False, True, "0", "-1", "000", "abc", "", "   "):
            with pytest.raises(LocalClaudeMemError):
                client.timeline(anchor=bad_anchor)
            with pytest.raises(LocalClaudeMemError):
                client.recall("architecture", anchor=bad_anchor)  # type: ignore[arg-type]
        assert len(state.requests) == before_tl

        # 3. _request_json() rejects Content-Length: +46, duplicate conflicting Content-Length,
        #    and 5000-digit JSON integers even under PYTHONINTMAXSTRDIGITS=0
        def _plus_cl(handler: http.server.BaseHTTPRequestHandler) -> None:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "+46")
            handler.end_headers()
            handler.wfile.write(b'{"status":"ok"}')

        state.raw_next = _plus_cl
        assert client.health().ok is False

        def _dup_cl(handler: http.server.BaseHTTPRequestHandler) -> None:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "15")
            handler.send_header("Content-Length", "99")
            handler.end_headers()
            handler.wfile.write(b'{"status":"ok"}')

        state.raw_next = _dup_cl
        dup_out = client.health()
        assert dup_out.ok is False
        assert dup_out.refusal_code == "invalid_content_length"

        # 5000-digit JSON int directly under PYTHONINTMAXSTRDIGITS=0 (no set_int_max_str_digits)
        state.huge_int_next = True
        if hasattr(sys, "set_int_max_str_digits") and hasattr(sys, "get_int_max_str_digits"):
            prev = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(0)
                huge_out = client.health()
                assert huge_out.ok is False
                assert huge_out.refusal_code == "invalid_json"
            finally:
                sys.set_int_max_str_digits(prev)

        # Excessive JSON depth (> 64) rejected
        def _deep_json(handler: http.server.BaseHTTPRequestHandler) -> None:
            raw = (("[" * 70) + "1" + ("]" * 70)).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        state.raw_next = _deep_json
        deep_out = client.health()
        assert deep_out.ok is False
        assert deep_out.refusal_code == "invalid_json"

        # 4. Non-finite JSON constants (NaN/Infinity/-Infinity) & float overflow (1e309)
        #    are refused before accepting any response, with ZERO semantic fallback,
        #    and CLI output stays valid strict JSON.
        def _send_raw_json(raw: bytes) -> Any:
            def _fn(handler: http.server.BaseHTTPRequestHandler) -> None:
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(raw)))
                handler.end_headers()
                handler.wfile.write(raw)

            return _fn

        state.requests.clear()
        state.semantic_raw_fn = _send_raw_json(b'{"context":"", "count":NaN}')
        nan_sem_res = client.recall("architecture decision nan semantic check", use_semantic=True)
        assert nan_sem_res.ok is False
        assert nan_sem_res.fallback_used is None
        assert nan_sem_res.observations == []
        assert [r["path"] for r in state.requests] == ["/api/health", "/api/context/semantic"]

        for bad_json_body in (
            b'{"context":"", "count":Infinity}',
            b'{"context":"", "count":-Infinity}',
            b'{"context":"", "count":1e309}',
        ):
            state.requests.clear()
            state.semantic_raw_fn = _send_raw_json(bad_json_body)
            bad_sem_res = client.recall(
                "architecture decision nonfinite semantic", use_semantic=True
            )
            assert bad_sem_res.ok is False
            assert bad_sem_res.fallback_used is None
            assert bad_sem_res.observations == []
            assert [r["path"] for r in state.requests] == [
                "/api/health",
                "/api/context/semantic",
            ]

        # Observation containing an Infinity field is rejected cleanly and CLI stays strict JSON
        state.raw_next = None
        state.search_override = None

        def _strict_parse_constant(tok: str) -> Any:
            raise ValueError(f"Non-standard JSON constant in CLI output: {tok}")

        state.semantic_raw_fn = _send_raw_json(
            b'{"observations":[{"id":17,"project":"sage-demo","score":Infinity}]}'
        )
        cli_inf = subprocess.run(
            [
                sys.executable,
                "-m",
                "examples.v2.claude_mem_mcp",
                "--project",
                "sage-demo",
                "--query",
                "architecture decision infinity cli check",
                "--semantic",
                "--worker-url",
                base_url,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed_cli_inf = json.loads(cli_inf.stdout, parse_constant=_strict_parse_constant)
        assert parsed_cli_inf["ok"] is False
        assert parsed_cli_inf["observations"] == []
        assert parsed_cli_inf["fallback_used"] is None

        # Also verify non-finite Infinity observation in /api/search is refused cleanly
        state.requests.clear()
        state.raw_next = _send_raw_json(
            b'{"observations":[{"id":17,"project":"sage-demo","score":Infinity}]}'
        )
        s_inf_out, s_inf_items = client.search("architecture")
        assert s_inf_out.ok is False
        assert s_inf_out.refusal_code == "invalid_json"
        assert s_inf_items == []

        # 5. Strictly positive decimal integer observation IDs: reject "bogus", "0", "-1", etc.
        state.timeline_override = (200, {"observations": [], "content": []})
        state.search_override = (
            200,
            {
                "observations": [
                    {"id": "bogus", "project": "sage-demo", "title": "Bogus string ID"},
                    {"id": "0", "project": "sage-demo", "title": "Zero string ID"},
                    {"id": "-1", "project": "sage-demo", "title": "Negative string ID"},
                    {"id": True, "project": "sage-demo", "title": "Bool ID"},
                    {"id": 1.5, "project": "sage-demo", "title": "Float ID"},
                ]
            },
        )
        state.batch_override = (
            200,
            {
                "observations": [
                    {"id": "bogus", "project": "sage-demo", "title": "Bogus string ID"}
                ]
            },
        )
        bogus_res = client.recall("architecture")
        assert bogus_res.observations == []
        assert bogus_res.omitted_unverified == 5
        assert any("malformed or missing-id" in n for n in bogus_res.notes)

        bogus_batch_out, bogus_batch_rows = client.get_observations_batch(["17"])
        assert bogus_batch_out.ok is True
        assert bogus_batch_rows == []
        assert bogus_batch_out.malformed_count == 1
        assert bogus_batch_out.missing_ids == ["17"]

        bad_req_batch_out, bad_req_batch_rows = client.get_observations_batch(["bogus"])
        assert bad_req_batch_out.ok is False
        assert bad_req_batch_rows == []

        state.search_override = None
        state.timeline_override = None
        state.batch_override = None
    finally:
        server.shutdown()
        server.server_close()
