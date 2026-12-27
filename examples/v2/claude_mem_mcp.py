"""Read-only, loopback-only local Claude-Mem (:37777) progressive-recall example for Sage v2.

This is a single-trusted-user, read-only local loopback demo (no runtime plugin
registration, no save/delete calls, no remote execution path, and no automatic
package installation or subprocess spawning).

Run from the repository root:
  python -m examples.v2.claude_mem_mcp --project sage-demo --query "architecture decision"

Expected JSON output when a local worker is running (or offline):
  {
    "mode": "local_loopback_readonly",
    "worker_url": "http://127.0.0.1:37777",
    "project": "sage-demo",
    "ok": false,
    "offline": true,
    "partial": false,
    "fallback_used": null,
    "omitted_unverified": 0,
    "observations": [],
    "errors": ["..."],
    "notes": [],
    "transmitted_fields": {
      "health": [],
      "search": [
        "format=json",
        "project",
        "query",
        "limit",
        "headers: X-Claude-Mem-Token / Authorization: Bearer (only when explicit auth configured)"
      ],
      "semantic": [
        "q (only when len(trimmed) >= 20)",
        "project",
        "limit",
        "headers: X-Claude-Mem-Token / Authorization: Bearer (only when explicit auth configured)"
      ],
      "timeline": [
        "project",
        "anchor XOR query",
        "headers: X-Claude-Mem-Token / Authorization: Bearer (only when explicit auth configured)"
      ],
      "observations_batch": [
        "ids",
        "project",
        "countAccess=false",
        "headers: X-Claude-Mem-Token / Authorization: Bearer (only when explicit auth configured)"
      ]
    }
  }

Data-transfer & assumption notice:
  Read-only does NOT mean zero data transfer. Each route sends the listed query,
  configured project, observation IDs, and (if explicitly configured) bearer/worker
  token headers to the local :37777 worker process, which may log requests locally.
  This example performs no redaction on outbound search queries and does not
  enforce multi-tenant authorization.

Other Claude-Mem transports (documented separately; NOT executed here):
  - Local stdio MCP: ``npx -y claude-mem@17.18.1 mcp`` (requires user-installed
    Node.js ^20.19.0 || >=22.12.0, Bun >=1.2.16, and one-time ``npx claude-mem install``).
  - Hosted Streamable-HTTP MCP: ``https://cmem.ai/api/mcp`` (requires an interactive
    OAuth 2.1 PKCE + RFC 7591 client; not configured or verified by this example).
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_WORKER_URL = "http://127.0.0.1:37777"
DEFAULT_PROJECT = "sage-demo"
DEFAULT_QUERY = "architecture decision"
USER_AGENT = "claude-mem-sage/0.1.0"
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_USER_PROMPT_LINE_RE = re.compile(r"\bUser\s+Prompt\s*#\d+\b", re.IGNORECASE)
_STRUCTURAL_ID_RE = re.compile(
    r"^(?:\|\s*(?:\*\*|\[)?#(\d+)\b(?:\*\*|\])?\s*\|"
    r"|\s*(?:[-*•]|\d+\.)?\s*(?:\*\*|\[)?(?:Observation\s+)?#(\d+)\b(?:\*\*|\])?(?=\s|$|[:\-–—.,;)\]]))"
)
_EXPLICIT_OBS_ID_RE = re.compile(
    r"\b(?:obs(?:ervation)?[_-]?id[:=\s]+#?|Observation\s+#)(\d+)\b",
    re.IGNORECASE,
)


class LocalClaudeMemError(ValueError):
    """Fail-closed validation error for local Claude-Mem inputs."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects rather than forwarding headers or requests."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _reject_control_chars(value: str, label: str) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise LocalClaudeMemError(f"{label} must not contain control characters")
    return value


def validate_project(project: str | None) -> str:
    """Require an explicit, single-line, host-configured project identifier."""
    if not isinstance(project, str):
        raise LocalClaudeMemError("project must be a non-empty string")
    _reject_control_chars(project, "project")
    cleaned = project.strip()
    if not cleaned:
        raise LocalClaudeMemError("project cannot be empty or whitespace-only")
    return cleaned


def is_loopback_hostname(hostname: str | None) -> bool:
    """Allow strictly numeric IPv4/IPv6/IPv4-mapped loopback literals (no DNS names)."""
    if not hostname:
        return False
    host = hostname.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "%" in host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def validate_loopback_url(worker_url: str) -> str:
    """Strictly allow root-only numeric loopback http(s) URLs with valid ports."""
    if not isinstance(worker_url, str):
        raise LocalClaudeMemError("worker_url must be a string")
    _reject_control_chars(worker_url, "worker_url")
    trimmed = worker_url.strip()
    if not trimmed:
        raise LocalClaudeMemError("worker_url cannot be empty")
    try:
        parsed = urllib.parse.urlsplit(trimmed)
    except ValueError as exc:
        raise LocalClaudeMemError(f"Malformed worker_url: {exc}") from exc
    if parsed.scheme not in {"http", "https"}:
        raise LocalClaudeMemError(f"Unsupported scheme {parsed.scheme!r}; expected http or https")
    if parsed.username is not None or parsed.password is not None:
        raise LocalClaudeMemError("Embedded user:pass credentials are forbidden in worker_url")
    if parsed.query or parsed.fragment:
        raise LocalClaudeMemError("worker_url must not contain query parameters or fragments")
    if parsed.path not in {"", "/"}:
        raise LocalClaudeMemError(
            f"Non-root worker_url path {parsed.path!r} rejected; expected root-only loopback URL"
        )
    if not parsed.netloc or any(ch.isspace() for ch in parsed.netloc):
        raise LocalClaudeMemError("Malformed worker_url authority")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LocalClaudeMemError(f"Invalid port in worker_url: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise LocalClaudeMemError(f"Port {port} out of valid range 1..65535")
    if not is_loopback_hostname(parsed.hostname):
        raise LocalClaudeMemError(
            f"Non-loopback or non-literal worker_url {parsed.hostname!r} rejected; "
            "only numeric loopback literals are allowed"
        )
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _payload_error_message(payload: Any) -> str | None:
    """Return an error message if a 200 JSON payload signals route failure."""
    if not isinstance(payload, dict):
        return None
    is_err = (
        payload.get("isError") is True
        or payload.get("ok") is False
        or payload.get("success") is False
    )
    if not is_err:
        return None
    for key in ("error", "message"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    content = payload.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                text = block["text"].strip()
                if text:
                    return text
    return "Worker returned an error payload"


def filter_records_by_project(records: Any, project: str) -> list[dict[str, Any]]:
    """Keep only dict rows whose explicit string ``project`` matches ``project``."""
    if not isinstance(records, list):
        return []
    out: list[dict[str, Any]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        item_project = item.get("project")
        if isinstance(item_project, str) and item_project.strip() == project:
            out.append(item)
    return out


def extract_structural_ids(text: str) -> list[str]:
    """Extract observation IDs strictly from structural row/list/label positions."""
    ids: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if not line.strip() or _USER_PROMPT_LINE_RE.search(line):
            continue
        match = _STRUCTURAL_ID_RE.match(line)
        if match:
            candidate = match.group(1) or match.group(2)
            if candidate and candidate not in seen:
                seen.add(candidate)
                ids.append(candidate)
            continue
        for exp in _EXPLICIT_OBS_ID_RE.finditer(line):
            candidate = exp.group(1)
            if candidate and candidate not in seen:
                seen.add(candidate)
                ids.append(candidate)
    return ids


@dataclass(frozen=True)
class LocalClaudeMemConfig:
    """Host-owned read-only loopback configuration (never populated from model arguments)."""

    project: str
    worker_url: str = DEFAULT_WORKER_URL
    token: str | None = field(default=None, repr=False)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(self, "project", validate_project(self.project))
        object.__setattr__(self, "worker_url", validate_loopback_url(self.worker_url))
        if self.token is not None:
            _reject_control_chars(self.token, "token")


@dataclass
class _HttpOutcome:
    ok: bool
    offline: bool = False
    status: int | None = None
    payload: Any = None
    error: str | None = None
    unsolicited_ids: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)
    ambiguous_ids: list[str] = field(default_factory=list)
    dropped_project_count: int = 0


@dataclass
class LocalRecallResult:
    ok: bool
    offline: bool = False
    partial: bool = False
    project: str = ""
    worker_url: str = DEFAULT_WORKER_URL
    observations: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    fallback_used: str | None = None
    omitted_unverified: int = 0


class LocalClaudeMemClient:
    """Read-only stdlib HTTP client for a local Claude-Mem (:37777) loopback worker."""

    def __init__(self, config: LocalClaudeMemConfig) -> None:
        self.config = config
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _validated_base_and_token(self) -> tuple[str, str | None]:
        base = validate_loopback_url(self.config.worker_url)
        validate_project(self.config.project)
        raw_token = self.config.token
        if raw_token is None:
            return base, None
        _reject_control_chars(raw_token, "token")
        return base, raw_token.strip() or None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query_params: Mapping[str, str | int] | None = None,
        json_body: Mapping[str, Any] | None = None,
        include_auth: bool = True,
    ) -> _HttpOutcome:
        base_url, live_token = self._validated_base_and_token()
        url = f"{base_url}{path}"
        if query_params:
            qs = urllib.parse.urlencode([(k, str(v)) for k, v in query_params.items()])
            if qs:
                url = f"{url}?{qs}"

        headers: dict[str, str] = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        body_bytes: bytes | None = None
        if json_body is not None:
            body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        if include_auth and path != "/api/health" and live_token is not None:
            headers["X-Claude-Mem-Token"] = live_token
            headers["Authorization"] = f"Bearer {live_token}"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        max_bytes = self.config.max_response_bytes
        try:
            with self._opener.open(req, timeout=self.config.timeout_seconds) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                raw_cl = resp.headers.get("Content-Length") if resp.headers else None
                expected_len: int | None = None
                if raw_cl is not None:
                    stripped_cl = raw_cl.strip()
                    if not stripped_cl.isdigit():
                        return _HttpOutcome(
                            ok=False, status=status, error=f"Invalid Content-Length: {raw_cl!r}"
                        )
                    norm_cl = stripped_cl.lstrip("0") or "0"
                    if len(norm_cl) > 20:
                        return _HttpOutcome(
                            ok=False, status=status, error=f"Invalid Content-Length: {raw_cl!r}"
                        )
                    expected_len = int(norm_cl)
                    if expected_len > max_bytes:
                        return _HttpOutcome(
                            ok=False,
                            status=status,
                            error=(
                                f"Response Content-Length {expected_len} "
                                f"exceeds {max_bytes} limit"
                            ),
                        )

                raw_bytes = resp.read(max_bytes + 1)
                if len(raw_bytes) > max_bytes:
                    return _HttpOutcome(
                        ok=False, status=status, error=f"Response body exceeded {max_bytes} bytes"
                    )
                if expected_len is not None and len(raw_bytes) < expected_len:
                    return _HttpOutcome(
                        ok=False,
                        offline=True,
                        status=status,
                        error=(
                            f"Truncated response: received {len(raw_bytes)} "
                            f"of {expected_len} bytes"
                        ),
                    )

                text = raw_bytes.decode("utf-8")
                parsed = json.loads(text) if text.strip() else None
                return _HttpOutcome(ok=True, status=status, payload=parsed)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                return _HttpOutcome(
                    ok=False, status=exc.code, error=f"HTTP redirect ({exc.code}) refused"
                )
            return _HttpOutcome(
                ok=False, offline=exc.code >= 500, status=exc.code, error=f"HTTP {exc.code}"
            )
        except urllib.error.URLError as exc:
            return _HttpOutcome(ok=False, offline=True, error=str(exc.reason))
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            return _HttpOutcome(ok=False, offline=True, error=str(exc))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            return _HttpOutcome(ok=False, offline=False, error=f"Invalid JSON response: {exc}")

    def health(self) -> _HttpOutcome:
        outcome = self._request_json("GET", "/api/health", include_auth=False)
        if not outcome.ok:
            return outcome
        err = _payload_error_message(outcome.payload)
        if err is not None:
            return _HttpOutcome(ok=False, status=outcome.status, error=f"health: {err}")
        if not isinstance(outcome.payload, dict):
            return _HttpOutcome(
                ok=False, status=outcome.status, error="health: malformed response shape"
            )
        return outcome

    def search(self, query: str, *, limit: int = 5) -> tuple[_HttpOutcome, list[dict[str, Any]]]:
        params: dict[str, str | int] = {
            "format": "json",
            "project": self.config.project,
            "limit": max(1, int(limit)),
        }
        if query.strip():
            params["query"] = query.strip()
        outcome = self._request_json("GET", "/api/search", query_params=params)
        if not outcome.ok:
            return outcome, []
        payload = outcome.payload
        err = _payload_error_message(payload)
        if err is not None:
            return _HttpOutcome(ok=False, status=outcome.status, error=err), []

        raw_items: Any = None
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            found = False
            for key in ("observations", "results", "items"):
                if key in payload:
                    found = True
                    raw_items = payload[key]
                    break
            if not found or not isinstance(raw_items, list):
                return (
                    _HttpOutcome(
                        ok=False,
                        status=outcome.status,
                        error="Malformed /api/search response shape",
                    ),
                    [],
                )
        else:
            return (
                _HttpOutcome(
                    ok=False,
                    status=outcome.status,
                    error="Malformed /api/search response shape",
                ),
                [],
            )

        filtered = filter_records_by_project(raw_items, self.config.project)
        dict_rows = sum(1 for item in raw_items if isinstance(item, dict))
        outcome.dropped_project_count = dict_rows - len(filtered)
        return outcome, filtered

    def semantic_search(
        self, query: str, *, limit: int = 5
    ) -> tuple[_HttpOutcome, list[dict[str, Any]], list[str], str | None]:
        trimmed = query.strip()
        if not trimmed:
            return _HttpOutcome(ok=True), [], [], None
        if len(trimmed) < 20:
            outcome, items = self.search(trimmed, limit=limit)
            return outcome, items, [], "short_query_lexical"

        outcome = self._request_json(
            "POST",
            "/api/context/semantic",
            json_body={"q": trimmed, "project": self.config.project, "limit": max(1, int(limit))},
        )
        sem_error: str | None = None
        if not outcome.ok:
            sem_error = outcome.error or "semantic request failed"
        else:
            payload = outcome.payload
            err = _payload_error_message(payload)
            if err is not None:
                sem_error = err
            elif isinstance(payload, list):
                filtered = filter_records_by_project(payload, self.config.project)
                outcome.dropped_project_count = sum(
                    1 for item in payload if isinstance(item, dict)
                ) - len(filtered)
                return outcome, filtered, [], None
            elif isinstance(payload, dict):
                structured_key = next(
                    (k for k in ("observations", "results", "items") if k in payload), None
                )
                if structured_key is not None:
                    structured = payload[structured_key]
                    if not isinstance(structured, list):
                        sem_error = "Malformed /api/context/semantic structured payload"
                    else:
                        filtered = filter_records_by_project(structured, self.config.project)
                        outcome.dropped_project_count = sum(
                            1 for item in structured if isinstance(item, dict)
                        ) - len(filtered)
                        return outcome, filtered, [], None
                elif "context" in payload:
                    raw_ctx = payload.get("context")
                    if not isinstance(raw_ctx, str):
                        sem_error = "Malformed /api/context/semantic context field"
                    elif raw_ctx.strip():
                        return (
                            outcome,
                            [],
                            extract_structural_ids(raw_ctx)[: max(1, int(limit))],
                            None,
                        )
                    else:
                        return outcome, [], [], None
                else:
                    sem_error = "Malformed /api/context/semantic response shape"
            else:
                sem_error = "Malformed /api/context/semantic response shape"

        fallback_outcome, items = self.search(trimmed, limit=limit)
        if not fallback_outcome.ok:
            combined = f"semantic ({sem_error}); lexical fallback ({fallback_outcome.error})"
            return (
                _HttpOutcome(
                    ok=False,
                    offline=outcome.offline and fallback_outcome.offline,
                    status=fallback_outcome.status,
                    error=combined,
                ),
                [],
                [],
                "semantic_to_lexical_failed",
            )
        return (
            fallback_outcome,
            items,
            [],
            f"semantic failed ({sem_error}); used lexical /api/search fallback",
        )

    def timeline(
        self,
        *,
        anchor: str | None = None,
        query: str | None = None,
    ) -> tuple[_HttpOutcome, list[dict[str, Any]], list[str]]:
        has_anchor = anchor is not None and bool(str(anchor).strip())
        has_query = query is not None and bool(query.strip())
        if has_anchor == has_query:
            raise LocalClaudeMemError("timeline requires anchor XOR query")
        params: dict[str, str | int] = {"project": self.config.project}
        if has_anchor and anchor is not None:
            params["anchor"] = str(anchor).strip()
        elif query is not None:
            params["query"] = query.strip()
        outcome = self._request_json("GET", "/api/timeline", query_params=params)
        if not outcome.ok:
            return outcome, [], []
        payload = outcome.payload
        err = _payload_error_message(payload)
        if err is not None:
            return _HttpOutcome(ok=False, status=outcome.status, error=err), [], []

        raw_items: Any = None
        has_content = False
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            has_content = isinstance(payload.get("content"), list)
            found_items = False
            for key in ("observations", "items", "timeline", "results"):
                if key in payload:
                    found_items = True
                    raw_items = payload[key]
                    break
            if found_items and not isinstance(raw_items, list):
                return (
                    _HttpOutcome(
                        ok=False,
                        status=outcome.status,
                        error="Malformed /api/timeline observations payload",
                    ),
                    [],
                    [],
                )
            if not found_items and not has_content:
                return (
                    _HttpOutcome(
                        ok=False,
                        status=outcome.status,
                        error="Malformed /api/timeline response shape",
                    ),
                    [],
                    [],
                )
        else:
            return (
                _HttpOutcome(
                    ok=False,
                    status=outcome.status,
                    error="Malformed /api/timeline response shape",
                ),
                [],
                [],
            )

        verified_items = filter_records_by_project(raw_items, self.config.project)
        verified_ids: list[str] = []
        excluded_ids: set[str] = set()
        if isinstance(raw_items, list):
            dict_count = sum(1 for entry in raw_items if isinstance(entry, dict))
            outcome.dropped_project_count = dict_count - len(verified_items)
            for entry in raw_items:
                if (
                    isinstance(entry, dict)
                    and (
                        not isinstance(entry.get("project"), str)
                        or entry["project"].strip() != self.config.project
                    )
                    and entry.get("id") is not None
                ):
                    excluded_ids.add(str(entry["id"]).strip())
        for item in verified_items:
            if item.get("id") is not None:
                sid = str(item["id"]).strip()
                if sid and sid not in verified_ids:
                    verified_ids.append(sid)

        candidate_ids: list[str] = []
        if isinstance(payload, dict) and isinstance(payload.get("content"), list):
            for block in payload["content"]:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    if "project" in block and (
                        not isinstance(block.get("project"), str)
                        or block["project"].strip() != self.config.project
                    ):
                        continue
                    for cid in extract_structural_ids(block["text"]):
                        if cid not in excluded_ids and cid not in candidate_ids:
                            candidate_ids.append(cid)
        return outcome, verified_items, [cid for cid in candidate_ids if cid not in verified_ids]

    def get_observations_batch(
        self, ids: Sequence[str]
    ) -> tuple[_HttpOutcome, list[dict[str, Any]]]:
        clean_ids: list[str] = []
        seen_req: set[str] = set()
        for raw_id in ids:
            sid = str(raw_id).strip()
            if sid and sid not in seen_req:
                seen_req.add(sid)
                clean_ids.append(sid)
        if not clean_ids:
            return _HttpOutcome(ok=True), []

        outcome = self._request_json(
            "POST",
            "/api/observations/batch",
            json_body={
                "ids": clean_ids,
                "project": self.config.project,
                "countAccess": False,
            },
        )
        if not outcome.ok:
            return outcome, []
        payload = outcome.payload
        err = _payload_error_message(payload)
        if err is not None:
            return _HttpOutcome(ok=False, status=outcome.status, error=err), []

        raw_items: Any = None
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            found = False
            for key in ("observations", "items"):
                if key in payload:
                    found = True
                    raw_items = payload[key]
                    break
            if not found or not isinstance(raw_items, list):
                return (
                    _HttpOutcome(
                        ok=False,
                        status=outcome.status,
                        error="Malformed /api/observations/batch response shape",
                    ),
                    [],
                )
        else:
            return (
                _HttpOutcome(
                    ok=False,
                    status=outcome.status,
                    error="Malformed /api/observations/batch response shape",
                ),
                [],
            )

        project_rows = filter_records_by_project(raw_items, self.config.project)
        outcome.dropped_project_count = sum(1 for r in raw_items if isinstance(r, dict)) - len(
            project_rows
        )

        # Intersect returned IDs strictly with requested IDs and detect ambiguity.
        by_id: dict[str, list[dict[str, Any]]] = {}
        unsolicited: list[str] = []
        for row in project_rows:
            raw_rid = row.get("id")
            rid = str(raw_rid).strip() if raw_rid is not None else ""
            if not rid or rid not in seen_req:
                unsolicited.append(rid or "<missing-id>")
                continue
            by_id.setdefault(rid, []).append(row)

        verified_rows: list[dict[str, Any]] = []
        ambiguous: list[str] = []
        missing: list[str] = []
        for req_id in clean_ids:
            matches = by_id.get(req_id, [])
            if not matches:
                missing.append(req_id)
            elif len(matches) > 1:
                ambiguous.append(req_id)
            else:
                verified_rows.append(matches[0])

        outcome.unsolicited_ids = unsolicited
        outcome.ambiguous_ids = ambiguous
        outcome.missing_ids = missing
        return outcome, verified_rows

    def recall(
        self,
        query: str,
        *,
        limit: int = 5,
        use_semantic: bool = False,
        anchor: str | None = None,
    ) -> LocalRecallResult:
        """Read-only 3-step progressive recall with strict end-to-end provenance checks."""
        health = self.health()
        if not health.ok:
            return LocalRecallResult(
                ok=False,
                offline=health.offline,
                partial=False,
                project=self.config.project,
                worker_url=self.config.worker_url,
                errors=[f"health: {health.error or 'unreachable'}"],
            )

        errors: list[str] = []
        notes: list[str] = []
        fallback_used: str | None = None
        omitted_unverified = 0
        any_offline = False
        batch_transport_failed = False
        max_items = max(1, int(limit))
        search_items: list[dict[str, Any]] = []
        sem_ids: list[str] = []

        if use_semantic:
            s_out, search_items, sem_ids, fb_note = self.semantic_search(query, limit=max_items)
            if fb_note == "short_query_lexical":
                fallback_used = "short_query_lexical"
                notes.append("query < 20 chars; used lexical /api/search")
            elif fb_note and fb_note.startswith("semantic failed"):
                fallback_used = "semantic_to_lexical"
                notes.append(fb_note)
        else:
            s_out, search_items = self.search(query, limit=max_items)

        if not s_out.ok:
            return LocalRecallResult(
                ok=False,
                offline=s_out.offline,
                partial=False,
                project=self.config.project,
                worker_url=self.config.worker_url,
                errors=[f"search: {s_out.error or 'failed'}"],
                notes=notes,
                fallback_used=fallback_used,
            )

        if s_out.dropped_project_count > 0:
            omitted_unverified += s_out.dropped_project_count
            notes.append(
                f"search omitted {s_out.dropped_project_count} row(s) "
                "with missing/mismatched project"
            )

        candidate_ids: list[str] = list(sem_ids)
        for item in search_items:
            raw_id = item.get("id")
            if raw_id is not None:
                sid = str(raw_id).strip()
                if sid and sid not in candidate_ids:
                    candidate_ids.append(sid)

        # Verify anchor provenance via batch BEFORE invoking /api/timeline.
        verified_anchor: str | None = None
        pre_verified_items: list[dict[str, Any]] = []
        if anchor is not None and anchor.strip():
            anchor_id = anchor.strip()
            a_out, a_items = self.get_observations_batch([anchor_id])
            if not a_out.ok:
                any_offline = any_offline or a_out.offline
                errors.append(f"anchor: {a_out.error or 'failed'}")
            else:
                if a_out.dropped_project_count > 0:
                    omitted_unverified += a_out.dropped_project_count
                if a_out.unsolicited_ids:
                    omitted_unverified += len(a_out.unsolicited_ids)
                    errors.append(
                        f"anchor: excluded unsolicited batch id(s) {a_out.unsolicited_ids}"
                    )
                if a_out.ambiguous_ids:
                    errors.append(
                        f"anchor: ambiguous batch response for id(s) {a_out.ambiguous_ids}"
                    )
                elif (
                    len(a_items) == 1
                    and a_items[0].get("id") is not None
                    and str(a_items[0]["id"]).strip() == anchor_id
                ):
                    verified_anchor = anchor_id
                    pre_verified_items = a_items
                else:
                    errors.append("anchor: missing or mismatched project/id provenance")
        elif candidate_ids:
            p_out, p_items = self.get_observations_batch(candidate_ids)
            if not p_out.ok:
                any_offline = any_offline or p_out.offline
                batch_transport_failed = True
                errors.append(f"batch_anchor: {p_out.error or 'failed'}")
            else:
                if p_out.dropped_project_count > 0:
                    omitted_unverified += p_out.dropped_project_count
                if p_out.unsolicited_ids:
                    omitted_unverified += len(p_out.unsolicited_ids)
                    errors.append(
                        "candidate_anchor: excluded unsolicited batch id(s) "
                        f"{p_out.unsolicited_ids}"
                    )
                if p_out.ambiguous_ids:
                    errors.append(
                        f"candidate_anchor: ambiguous batch id(s) {p_out.ambiguous_ids}"
                    )
                if p_out.missing_ids:
                    omitted_unverified += len(p_out.missing_ids)
                    errors.append(
                        f"candidate_anchor: unverified candidate id(s) {p_out.missing_ids}"
                    )
                pre_verified_items = p_items
                verified_set = {
                    str(it.get("id", "")).strip()
                    for it in p_items
                    if it.get("id") is not None
                }
                for cid in candidate_ids:
                    if cid in verified_set:
                        verified_anchor = cid
                        break

        tl_items: list[dict[str, Any]] = []
        tl_unverified_ids: list[str] = []
        if verified_anchor is not None:
            tl_out, tl_items, tl_unverified_ids = self.timeline(anchor=verified_anchor)
        elif query.strip() and not errors and not candidate_ids:
            tl_out, tl_items, tl_unverified_ids = self.timeline(query=query.strip())
        else:
            tl_out = _HttpOutcome(ok=True)

        if not tl_out.ok:
            any_offline = any_offline or tl_out.offline
            errors.append(f"timeline: {tl_out.error or 'failed'}")
        elif tl_out.dropped_project_count > 0:
            omitted_unverified += tl_out.dropped_project_count
            notes.append(
                f"timeline omitted {tl_out.dropped_project_count} row(s) "
                "with missing/mismatched project"
            )

        verified_candidate_ids = [
            str(it["id"]).strip()
            for it in pre_verified_items
            if it.get("id") is not None and str(it["id"]).strip()
        ]
        merged_ids: list[str] = []
        for sid in [
            *verified_candidate_ids,
            *[
                str(item["id"]).strip()
                for item in tl_items
                if item.get("id") is not None
            ],
            *tl_unverified_ids,
        ]:
            if sid and sid not in merged_ids:
                merged_ids.append(sid)

        batch_ids = merged_ids[:max_items]
        observations: list[dict[str, Any]] = []
        if batch_ids:
            b_out, b_items = self.get_observations_batch(batch_ids)
            if not b_out.ok:
                any_offline = any_offline or b_out.offline
                errors.append(f"batch: {b_out.error or 'failed'}")
                observations = (pre_verified_items or search_items)[:max_items]
            else:
                observations = b_items[:max_items]
                if b_out.dropped_project_count > 0:
                    omitted_unverified += b_out.dropped_project_count
                if b_out.unsolicited_ids:
                    omitted_unverified += len(b_out.unsolicited_ids)
                    errors.append(
                        f"batch: excluded unsolicited id(s) {b_out.unsolicited_ids}"
                    )
                if b_out.ambiguous_ids:
                    errors.append(f"batch: ambiguous id(s) {b_out.ambiguous_ids}")
                if b_out.missing_ids:
                    omitted_unverified += len(b_out.missing_ids)
                    errors.append(f"batch: unverified/missing id(s) {b_out.missing_ids}")
        elif not errors:
            observations = pre_verified_items[:max_items]
        elif batch_transport_failed and anchor is None and search_items:
            observations = search_items[:max_items]

        partial = bool(errors) and bool(observations)
        return LocalRecallResult(
            ok=not errors,
            offline=any_offline,
            partial=partial,
            project=self.config.project,
            worker_url=self.config.worker_url,
            observations=observations,
            errors=errors,
            notes=notes,
            fallback_used=fallback_used,
            omitted_unverified=omitted_unverified,
        )


def run_local_recall(
    *,
    project: str,
    query: str,
    worker_url: str = DEFAULT_WORKER_URL,
    token: str | None = None,
    limit: int = 5,
    use_semantic: bool = False,
    anchor: str | None = None,
) -> dict[str, Any]:
    config = LocalClaudeMemConfig(
        project=project,
        worker_url=worker_url,
        token=token,
    )
    res = LocalClaudeMemClient(config).recall(
        query,
        limit=limit,
        use_semantic=use_semantic,
        anchor=anchor,
    )
    return {
        "mode": "local_loopback_readonly",
        "worker_url": res.worker_url,
        "project": res.project,
        "ok": res.ok,
        "offline": res.offline,
        "partial": res.partial,
        "fallback_used": res.fallback_used,
        "omitted_unverified": res.omitted_unverified,
        "observations": res.observations,
        "errors": res.errors,
        "notes": res.notes,
        "transmitted_fields": {
            "health": [],
            "search": [
                "format=json",
                "project",
                "query",
                "limit",
                "headers: X-Claude-Mem-Token / Authorization: Bearer "
                "(only when explicit auth configured)",
            ],
            "semantic": [
                "q (only when len(trimmed) >= 20; falls back to /api/search on <20 chars or error)",
                "project",
                "limit",
                "headers: X-Claude-Mem-Token / Authorization: Bearer "
                "(only when explicit auth configured)",
            ],
            "timeline": [
                "project",
                "anchor XOR query",
                "headers: X-Claude-Mem-Token / Authorization: Bearer "
                "(only when explicit auth configured)",
            ],
            "observations_batch": [
                "ids",
                "project",
                "countAccess=false",
                "headers: X-Claude-Mem-Token / Authorization: Bearer "
                "(only when explicit auth configured)",
            ],
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only local loopback Claude-Mem (:37777) progressive recall demo.",
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("CLAUDE_MEM_PROJECT") or DEFAULT_PROJECT,
        help="Host-configured project scope (outside model-supplied arguments).",
    )
    parser.add_argument("--query", default=DEFAULT_QUERY, help="Read-only search query.")
    parser.add_argument("--limit", type=int, default=5, help="Max observations.")
    parser.add_argument(
        "--worker-url",
        default=DEFAULT_WORKER_URL,
        help="Explicit numeric loopback worker URL (default: http://127.0.0.1:37777).",
    )
    parser.add_argument(
        "--use-token-env",
        action="store_true",
        help="Explicitly opt in to reading CLAUDE_MEM_TOKEN for the configured local worker.",
    )
    parser.add_argument(
        "--semantic",
        action="store_true",
        help="Use POST /api/context/semantic when len(query.strip()) >= 20.",
    )
    parser.add_argument("--anchor", default=None, help="Optional explicit anchor ID.")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    explicit_token = os.environ.get("CLAUDE_MEM_TOKEN") or None if args.use_token_env else None
    output = run_local_recall(
        project=args.project,
        query=args.query,
        worker_url=args.worker_url,
        token=explicit_token,
        limit=args.limit,
        use_semantic=args.semantic,
        anchor=args.anchor,
    )
    print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
