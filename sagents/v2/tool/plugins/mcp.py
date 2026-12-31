"""Native MCP tools projected into the v2 Tool provider contracts.

The bridge intentionally opens a short-lived MCP session for discovery or one
tool call. This is slower than a production pool, but it keeps lifecycle and
cancellation ownership correct across asyncio/AnyIO tasks. A host can replace
``session_factory`` with a durable pool without changing AgentLoopEngine.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from time import monotonic, perf_counter
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

from sagents.v2.contracts.common import StrictModel
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.items import ImageBlock, JsonBlock, TextBlock
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.tool.contracts import (
    IdempotencyStrategy,
    ReconcileResult,
    ReconcileState,
    ResumeStrategy,
    SideEffectLevel,
    ToolCall,
    ToolDefinition,
    ToolExecutionResult,
)
from sagents.v2.tool._idempotency import call_fingerprint
from sagents.v2.tool.plugins._shared.mcp_session import McpClientSession as McpClientSession
from sagents.v2.tool.plugins._shared.mcp_session import sdk_session as _sdk_session
from sagents.v2.runtime.observability.logs import get_logger

LOGGER = get_logger(__name__)
_CATALOG_TTL_SECONDS = 300
_RESULT_SCAN_END = object()


def _is_unknown_property(error: ValidationError) -> bool:
    return error.validator in {"additionalProperties", "unevaluatedProperties"} or any(
        _is_unknown_property(child) for child in error.context
    )


class McpServerConfig(StrictModel):
    """Persistable MCP transport configuration without runtime objects."""

    name: str = Field(min_length=1, max_length=255)
    protocol: Literal["stdio", "sse", "streamable_http"]
    url: str | None = None
    api_key: SecretStr | None = None
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=30, gt=0)
    # Connection/initialization and discovery are bounded independently of work.
    # Legacy null selections use the bounded default too. Long tools may opt
    # into a larger finite deadline; timeout recovery belongs to the Agent.
    call_timeout_seconds: float = Field(default=7200, gt=0, allow_inf_nan=False)
    required: bool = True
    max_tools: int = Field(default=256, gt=0, le=10_000)
    max_pages: int = Field(default=64, gt=0, le=1_024)
    max_schema_bytes: int = Field(default=262_144, gt=0, le=16_777_216)
    max_result_bytes: int = Field(default=4_194_304, gt=0, le=67_108_864)

    @field_validator("call_timeout_seconds", mode="before")
    @classmethod
    def default_call_timeout(cls, value):
        return 7200 if value is None else value

    @model_validator(mode="after")
    def validate_transport(self) -> "McpServerConfig":
        if self.protocol == "stdio":
            if not self.command:
                raise ValueError("stdio MCP requires command")
            if self.url is not None:
                raise ValueError("stdio MCP cannot define URL")
            return self
        if not self.url:
            raise ValueError(f"{self.protocol} MCP requires URL")
        parsed = urlsplit(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("MCP URL must be an absolute http(s) URL")
        if self.command is not None:
            raise ValueError(f"{self.protocol} MCP cannot define command")
        return self


McpSessionFactory = Callable[[McpServerConfig], Any]


class McpToolPlugin:
    """Tool plugin backed by explicitly configured external MCP servers.

    External MCP tools cannot use the local Python decorator because their
    definitions are owned by another process.  Their ``list_tools`` response
    is the authoritative declaration and is projected into the same Tool
    Catalog/Executor contracts used by decorator-backed local plugins.
    """

    plugin_id = "sage.tool.mcp"
    name = "MCP Tool provider"
    description = (
        "Bridges configured MCP servers into the Sage Tool catalog and executor."
    )

    @property
    def capabilities(self) -> dict[str, bool]:
        return {
            "durable_operation_ledger": False,
            "supports_restart_reconciliation": False,
            "protocol_exactly_once": False,
        }

    def __init__(
        self,
        servers: tuple[McpServerConfig, ...],
        *,
        session_factory: McpSessionFactory | None = None,
    ) -> None:
        self.servers = tuple(sorted(servers, key=lambda value: value.name))
        self.session_factory = session_factory or _sdk_session
        self._routes: dict[str, tuple[McpServerConfig, str]] = {}
        self._definitions: dict[str, ToolDefinition] = {}
        self._results: dict[str, ToolExecutionResult] = {}
        self._failures: dict[str, RuntimeErrorInfo] = {}
        self._inflight: dict[str, asyncio.Future[ToolExecutionResult]] = {}
        self._operation_keys: dict[str, str] = {}
        self._call_fingerprints: dict[str, str] = {}
        self._call_run_ids: dict[str, str] = {}
        self._discovery_errors: dict[str, RuntimeErrorInfo] = {}
        self._lock = asyncio.Lock()
        self._discovery_fingerprint = self.servers_fingerprint(self.servers)
        self._server_catalogs: dict[str, tuple[
            dict[str, ToolDefinition], dict[str, tuple[McpServerConfig, str]],
        ]] = {}
        self._catalog_expires_at: dict[str, float] = {}
        self._discovery_retry: dict[str, tuple[int, float]] = {}
        self._discovery_task: asyncio.Task[None] | None = None
        self._discovery_generation = 0

    @staticmethod
    def servers_fingerprint(servers: tuple[McpServerConfig, ...]) -> str:
        payload = []
        for value in sorted(servers, key=lambda item: item.name):
            entry = value.model_dump(mode="json")
            # Persisted configuration stays redacted; cache identity must still
            # change on credential rotation. Never expose the credential itself.
            entry["api_key"] = (
                hashlib.sha256(value.api_key.get_secret_value().encode()).hexdigest()
                if value.api_key is not None
                else None
            )
            payload.append(entry)
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    def discovery_errors(self) -> dict[str, RuntimeErrorInfo]:
        return dict(self._discovery_errors)

    def tool_counts_by_server(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for server, _remote in self._routes.values():
            counts[server.name] = counts.get(server.name, 0) + 1
        return counts

    def invalidate_discovery(self) -> None:
        self._discovery_generation += 1
        self._server_catalogs.clear()
        self._catalog_expires_at.clear()
        self._discovery_retry.clear()
        self._definitions = {}
        self._routes = {}
        self._discovery_errors = {}
        self._discovery_task = None
        self._discovery_fingerprint = self.servers_fingerprint(self.servers)

    async def list_tools(self, *, run_id: str) -> tuple[ToolDefinition, ...]:
        del run_id
        await self._refresh_discovery()
        return self._catalog_result()

    async def _refresh_discovery(
        self, rejected: ToolDefinition | None = None
    ) -> None:
        while True:
            fingerprint = self.servers_fingerprint(self.servers)
            async with self._lock:
                if self._discovery_fingerprint != fingerprint:
                    self.invalidate_discovery()
                if rejected is not None:
                    # Another observer may already have refreshed this definition.
                    if self._definitions.get(rejected.name) is not rejected:
                        return
                if self._discovery_task is None:
                    if rejected is None:
                        now = monotonic()
                        pending = tuple(
                            server for server in self.servers
                            if self._catalog_expires_at.get(server.name, 0.0) <= now
                            and self._discovery_retry.get(server.name, (0, 0.0))[1] <= now
                        )
                    else:
                        pending = (self._routes[rejected.name][0],)
                    if not pending:
                        return
                    self._discovery_task = asyncio.create_task(
                        self._discover_tools(pending, self._discovery_generation, fingerprint)
                    )
                    self._discovery_task.add_done_callback(self._discovery_finished)
                task = self._discovery_task
            # Observers do not own this shared read-only discovery task.
            await asyncio.shield(task)

    def _catalog_result(self) -> tuple[ToolDefinition, ...]:
        for server in self.servers:
            if server.required and server.name in self._discovery_errors:
                raise SageV2Error(self._discovery_errors[server.name])
        return tuple(self._definitions[name] for name in sorted(self._definitions))

    def _discovery_finished(self, task) -> None:
        if self._discovery_task is task:
            self._discovery_task = None
        if not task.cancelled():
            task.exception()  # Retrieve failures even when all observers detached.

    def _record_discovery_error(self, name: str, error: RuntimeErrorInfo) -> None:
        self._server_catalogs.pop(name, None)
        self._catalog_expires_at.pop(name, None)
        self._discovery_errors[name] = error
        attempts = min(self._discovery_retry.get(name, (0, 0.0))[0] + 1, 6)
        self._discovery_retry[name] = (attempts, monotonic() + min(30, 2 ** (attempts - 1)))

    async def _discover_tools(
        self, pending: tuple[McpServerConfig, ...], generation: int, fingerprint: str
    ) -> None:
        results = await asyncio.gather(*(self._discover_server(server) for server in pending))
        async with self._lock:
            if (generation != self._discovery_generation
                    or fingerprint != self.servers_fingerprint(self.servers)):
                return
            for server, raw_tools, error in results:
                name = server.name
                if error is not None:
                    self._record_discovery_error(name, error)
                    continue
                try:
                    self._server_catalogs[name] = self._project_tools(server, raw_tools or ())
                except SageV2Error as exc:
                    self._record_discovery_error(name, exc.info)
                else:
                    self._catalog_expires_at[name] = monotonic() + _CATALOG_TTL_SECONDS
                    self._discovery_errors.pop(name, None)
                    self._discovery_retry.pop(name, None)

            definitions: dict[str, ToolDefinition] = {}
            routes: dict[str, tuple[McpServerConfig, str]] = {}
            for server in self.servers:
                catalog = self._server_catalogs.get(server.name)
                if catalog is None:
                    continue
                server_definitions, server_routes = catalog
                collisions = definitions.keys() & server_definitions.keys()
                if collisions:
                    error = self._error(
                        "mcp.tool_name_collision", f"multiple MCP tools map to {min(collisions)!r}",
                        ErrorCategory.CONFLICT,
                    )
                    self._record_discovery_error(server.name, error.info)
                    continue
                definitions.update(server_definitions)
                routes.update(server_routes)
            if any(server.required and server.name in self._discovery_errors for server in self.servers):
                definitions, routes = {}, {}
            self._definitions, self._routes = definitions, routes

    async def _discover_server(
        self, server: McpServerConfig
    ) -> tuple[McpServerConfig, tuple[Any, ...] | None, RuntimeErrorInfo | None]:
        started = perf_counter()
        connected = listed = None
        outcome = "failed"
        tool_count = 0
        try:
            async with self.session_factory(server) as session:
                connected = perf_counter()
                raw_tools = await self._list_server_tools(server, session)
                listed = perf_counter()
                tool_count = len(raw_tools)
            outcome = "completed"
        except SageV2Error as error:
            return server, None, error.info
        except Exception as exc:
            # Discovery is read-only and happens before a tool call is
            # dispatched, so its failure cannot leave an uncertain side
            # effect behind and is safe to retry.
            error = self._provider_error(
                "mcp.discovery_failed",
                server,
                exc,
                category=ErrorCategory.PROVIDER_TRANSIENT,
            )
            return server, None, error.info
        finally:
            finished = perf_counter()
            LOGGER.debug("mcp.discovery.completed", "MCP 工具发现结束",
                server=server.name, protocol=server.protocol, outcome=outcome,
                duration_ms=round((finished - started) * 1000, 3), tool_count=tool_count,
                connect_ms=round(((connected or finished) - started) * 1000, 3),
                list_tools_ms=round(((listed or finished) - connected) * 1000, 3) if connected else None,
                close_ms=round((finished - listed) * 1000, 3) if listed else None)
        return server, raw_tools, None

    async def _list_server_tools(
        self, server: McpServerConfig, session: Any
    ) -> tuple[Any, ...]:
        """Read every MCP catalog page with bounded, loop-safe pagination."""

        tools: list[Any] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _page in range(server.max_pages):
            request = (
                session.list_tools() if cursor is None else session.list_tools(cursor)
            )
            response = await asyncio.wait_for(
                request,
                timeout=server.timeout_seconds,
            )
            tools.extend(tuple(_value(response, "tools", ()) or ()))
            if len(tools) > server.max_tools:
                raise self._error(
                    "mcp.tool_catalog_too_large",
                    f"MCP server {server.name!r} returned more than the configured "
                    f"{server.max_tools}-tool limit",
                    ErrorCategory.PROVIDER_PERMANENT,
                    metadata={"server": server.name, "limit": server.max_tools},
                )
            next_cursor = _value(response, "nextCursor", None) or _value(
                response, "next_cursor", None
            )
            if next_cursor is None:
                return tuple(tools)
            cursor = str(next_cursor)
            if not cursor or cursor in seen_cursors:
                raise self._error(
                    "mcp.pagination_invalid",
                    f"MCP server {server.name!r} returned a repeated or empty cursor",
                    ErrorCategory.PROVIDER_PERMANENT,
                    metadata={"server": server.name},
                )
            seen_cursors.add(cursor)
        raise self._error(
            "mcp.pagination_limit_exceeded",
            f"MCP server {server.name!r} exceeded the configured "
            f"{server.max_pages}-page limit",
            ErrorCategory.PROVIDER_PERMANENT,
            metadata={"server": server.name, "limit": server.max_pages},
        )

    async def get_tool(self, name: str, *, run_id: str) -> ToolDefinition:
        route = self._routes.get(name)
        if route is None or self._catalog_expires_at[route[0].name] <= monotonic():
            await self.list_tools(run_id=run_id)
        try:
            return self._definitions[name]
        except KeyError as exc:
            raise self._error(
                "tool.not_found", f"MCP tool {name!r} is not registered"
            ) from exc

    async def execute(
        self, call: ToolCall, context: RequestContext
    ) -> ToolExecutionResult:
        del context
        fingerprint = call_fingerprint(call)
        rejected_route: tuple[McpServerConfig, str] | None = None
        while True:
            async with self._lock:
                bound = self._call_fingerprints.get(call.idempotency_key)
                if bound is not None and bound != fingerprint:
                    raise self._error(
                        "tool.idempotency_conflict",
                        "idempotency key was already bound to a different Tool call",
                        ErrorCategory.CONFLICT,
                        metadata={"side_effect_state": "not_applied"},
                    )
                previous = self._results.get(call.idempotency_key)
                failure = self._failures.get(call.idempotency_key)
                if previous is not None:
                    return previous
                if failure is not None:
                    raise SageV2Error(failure)
                future = self._inflight.get(call.idempotency_key)
                owner = future is None
                if future is not None:
                    break

                route = self._routes.get(call.tool_name)
                definition = self._definitions.get(call.tool_name)
                if rejected_route is not None and route != rejected_route:
                    raise self._error(
                        "mcp.tool_changed",
                        f"MCP tool {call.tool_name!r} changed during catalog refresh",
                        metadata={"side_effect_state": "not_applied"},
                    )
                if route is None or definition is None:
                    raise self._error(
                        "tool.not_found", f"MCP tool {call.tool_name!r} is not registered",
                        metadata={"side_effect_state": "not_applied"},
                    )
                server, remote_name = route
                if rejected_route is not None or self._catalog_expires_at[server.name] > monotonic():
                    try:
                        Draft202012Validator(definition.input_schema).validate(call.arguments)
                    except ValidationError as exc:
                        if rejected_route is not None or not _is_unknown_property(exc):
                            raise self._error(
                                "tool.arguments_invalid",
                                exc.message,
                                ErrorCategory.VALIDATION,
                                metadata={"side_effect_state": "not_applied"},
                            ) from exc
                        rejected_route = route
                    else:
                        future = asyncio.get_running_loop().create_future()
                        self._inflight[call.idempotency_key] = future
                        self._operation_keys[call.operation_id] = call.idempotency_key
                        self._call_fingerprints[call.idempotency_key] = fingerprint
                        self._call_run_ids[call.idempotency_key] = call.owner_run_id
                        break

            try:
                if rejected_route is None:
                    await self.list_tools(run_id=call.owner_run_id)
                else:
                    await self._refresh_discovery(definition)
                    if (error := self._discovery_errors.get(server.name)) is not None:
                        raise SageV2Error(error)
                    self._catalog_result()
            except SageV2Error as exc:
                raise SageV2Error(
                    exc.info.model_copy(update={
                        "metadata": {**exc.info.metadata, "side_effect_state": "not_applied"},
                    })
                ) from exc
        if not owner:
            return await asyncio.shield(future)
        try:
            response, cleanup_error = await self._request(server, remote_name, call)
        except asyncio.CancelledError as exc:
            error = self._provider_error(
                "mcp.result_cancelled",
                server,
                RuntimeError("tool call was cancelled before a result was received"),
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                metadata={
                    "mcp_result_received": False,
                    "transport_failure": "cancelled",
                },
            )
            async with self._lock:
                self._failures[call.idempotency_key] = error.info
                if not future.done():
                    future.set_exception(exc)
                    future.exception()
            raise
        except SageV2Error as error:
            async with self._lock:
                self._failures[call.idempotency_key] = error.info
                if not future.done():
                    future.set_exception(error)
                    future.exception()
            raise
        else:
            try:
                result = self._project_result(call, server, remote_name, response)
                if cleanup_error is not None:
                    result = result.model_copy(
                        update={
                            "metadata": {
                                **result.metadata,
                                "mcp_cleanup_error": cleanup_error,
                            }
                        }
                    )
            except Exception as exc:
                error = self._provider_error(
                    "mcp.result_invalid",
                    server,
                    exc,
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    metadata={
                        "mcp_result_received": True,
                        "tool_result_received": True,
                    },
                )
                async with self._lock:
                    self._failures[call.idempotency_key] = error.info
                    if not future.done():
                        future.set_exception(error)
                        future.exception()
                raise error from exc
            async with self._lock:
                self._results[call.idempotency_key] = result
                if not future.done():
                    future.set_result(result)
            return result
        finally:
            async with self._lock:
                self._inflight.pop(call.idempotency_key, None)
                self._operation_keys.pop(call.operation_id, None)

    async def _request(
        self, server: McpServerConfig, remote_name: str, call: ToolCall
    ) -> tuple[Any, str | None]:
        # Only failure while awaiting call_tool has an unknown remote outcome.
        # Opening the session cannot dispatch this call; closing it cannot undo
        # an authoritative response that has already arrived.
        phase = "connect"
        response = None
        try:
            async with self.session_factory(server) as session:
                phase = "call"
                response = await asyncio.wait_for(
                    session.call_tool(remote_name, call.arguments),
                    timeout=server.call_timeout_seconds,
                )
                if response is None:
                    raise RuntimeError("MCP tool returned no response")
                phase = "cleanup"
        except Exception as exc:
            if phase == "cleanup":
                return response, self._exception_details(exc)
            if phase == "call":
                from mcp.shared.exceptions import McpError
                from mcp.types import INVALID_PARAMS

                # AnyIO may wrap a single JSON-RPC rejection in nested task groups.
                cause = exc
                while isinstance(cause, BaseExceptionGroup) and len(cause.exceptions) == 1:
                    cause = cause.exceptions[0]
                if isinstance(cause, McpError) and cause.error.code == INVALID_PARAMS:
                    raise self._error(
                        "tool.arguments_invalid", cause.error.message,
                        metadata={"side_effect_state": "not_applied"},
                    ) from exc
            timeout = self._is_timeout(exc)
            before_dispatch = phase == "connect"
            diagnostic = (
                RuntimeError(
                    f"Tool did not return within {server.call_timeout_seconds:g} seconds; "
                    f"{self._exception_details(exc)}"
                )
                if timeout and not before_dispatch and server.call_timeout_seconds is not None
                else exc
            )
            raise self._provider_error(
                "mcp.connection_failed"
                if before_dispatch
                else ("mcp.result_timeout" if timeout else "mcp.result_not_received"),
                server,
                diagnostic,
                category=(
                    ErrorCategory.PROVIDER_TRANSIENT
                    if before_dispatch
                    else ErrorCategory.UNCERTAIN_SIDE_EFFECT
                ),
                metadata={
                    "mcp_result_received": False,
                    "mcp_phase": phase,
                    "timeout_seconds": (
                        server.timeout_seconds if before_dispatch else server.call_timeout_seconds
                    ),
                    "transport_failure": "timeout" if timeout else "connection",
                    **({"side_effect_state": "not_applied"} if before_dispatch else {}),
                },
            ) from exc
        return response, None

    @staticmethod
    def _is_timeout(exc: BaseException) -> bool:
        if isinstance(exc, BaseExceptionGroup):
            return all(McpToolPlugin._is_timeout(child) for child in exc.exceptions)
        return isinstance(exc, TimeoutError)

    @staticmethod
    def _exception_details(exc: BaseException) -> str:
        # ExceptionGroup.__str__ hides the leaf errors. Retain bounded details
        # for diagnosis without copying an entire traceback into the ledger.
        details = []
        pending = [(exc, 0)]
        while pending and len(details) < 16:
            error, depth = pending.pop()
            details.append(f"{type(error).__name__}: {error}"[:1024])
            if depth >= 8:
                continue
            children = error.exceptions if isinstance(error, BaseExceptionGroup) else ()
            if children:
                pending.extend((child, depth + 1) for child in reversed(children))
            elif error.__cause__ is not None:
                pending.append((error.__cause__, depth + 1))
        return " | ".join(details)[:8192]

    def _project_result(
        self,
        call: ToolCall,
        server: McpServerConfig,
        remote_name: str,
        response: Any,
    ) -> ToolExecutionResult:
        response_bytes = None
        if not _obviously_oversized_result(response, server.max_result_bytes):
            encoded = (
                response.model_dump_json()
                if _is_sdk_model(response)
                else json.dumps(
                    _dump(response), ensure_ascii=False, separators=(",", ":"), default=str,
                )
            )
            response_bytes = len(encoded) if encoded.isascii() else len(encoded.encode("utf-8"))
            del encoded
        result_truncated = response_bytes is None or response_bytes > server.max_result_bytes
        remote_meta = _value(response, "_meta", _value(response, "meta", None))
        content = (
            (
                TextBlock(
                    text=(
                        "MCP result omitted because it exceeded the configured "
                        f"{server.max_result_bytes}-byte limit."
                    )
                ),
            )
            if result_truncated
            else self._content(response)
        )
        return ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=content,
            error=(
                RuntimeErrorInfo(
                    code="mcp.tool_error",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message=self._error_text(response),
                    safe_to_resume=True,
                    metadata={
                        "server": server.name,
                        "tool": remote_name,
                        "mcp_result_received": True,
                        "tool_result_received": True,
                    },
                )
                if bool(_value(response, "isError", False))
                else None
            ),
            metadata={
                "mcp_server": server.name,
                "mcp_tool": remote_name,
                "mcp_result_received": True,
                "tool_result_received": True,
                "mcp_result_truncated": result_truncated,
                "mcp_result_size_bytes": response_bytes,
                **({"mcp_meta": remote_meta} if isinstance(remote_meta, dict) and remote_meta and not result_truncated else {}),
            },
        )

    async def release_run(self, run_id: str) -> None:
        """Release terminal Run state without disturbing in-flight calls."""

        async with self._lock:
            keys = {
                key
                for key, owner_run_id in self._call_run_ids.items()
                if owner_run_id == run_id and key not in self._inflight
            }
            for key in keys:
                self._results.pop(key, None)
                self._failures.pop(key, None)
                self._call_fingerprints.pop(key, None)
                self._call_run_ids.pop(key, None)

    @classmethod
    def _project_tools(
        cls,
        server: McpServerConfig,
        raw_tools: tuple[Any, ...],
    ) -> tuple[
        dict[str, ToolDefinition],
        dict[str, tuple[McpServerConfig, str]],
    ]:
        definitions: dict[str, ToolDefinition] = {}
        routes: dict[str, tuple[McpServerConfig, str]] = {}
        for raw in raw_tools:
            remote_name = str(_value(raw, "name", "") or "").strip()
            if not remote_name:
                continue
            public_name = cls._public_name(server.name, remote_name)
            if public_name in definitions:
                raise cls._error(
                    "mcp.tool_name_collision",
                    f"multiple MCP tools map to {public_name!r}",
                    ErrorCategory.CONFLICT,
                )
            schema = _value(raw, "inputSchema", None) or _value(
                raw, "input_schema", None
            )
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            try:
                schema_bytes = len(
                    json.dumps(
                        schema,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
                Draft202012Validator.check_schema(schema)
            except (SchemaError, TypeError, ValueError) as exc:
                raise cls._error(
                    "mcp.tool_schema_invalid",
                    f"MCP tool {public_name!r} returned an invalid input schema: {exc}",
                    ErrorCategory.PROVIDER_PERMANENT,
                    metadata={"server": server.name, "tool": remote_name},
                ) from exc
            if schema_bytes > server.max_schema_bytes:
                raise cls._error(
                    "mcp.tool_schema_too_large",
                    f"MCP tool {public_name!r} schema exceeds the configured "
                    f"{server.max_schema_bytes}-byte limit",
                    ErrorCategory.PROVIDER_PERMANENT,
                    metadata={
                        "server": server.name,
                        "tool": remote_name,
                        "size_bytes": schema_bytes,
                        "limit_bytes": server.max_schema_bytes,
                    },
                )
            definitions[public_name] = ToolDefinition(
                name=public_name,
                description=str(_value(raw, "description", "") or "")[:4096],
                input_schema=schema,
                # MCP annotations are untrusted hints and there is no
                # protocol-wide exactly-once guarantee. A lost response may
                # therefore hide a completed remote write.
                side_effect_level=SideEffectLevel.WRITE,
                idempotency_strategy=IdempotencyStrategy.RECONCILE_ONLY,
                resume_strategy=ResumeStrategy.AGENT_RECOVERY,
                # Check local receipts before asking the model to inspect the
                # remote task. This does not imply durable remote reconciliation.
                supports_reconciliation=True,
                approval_key=cls.approval_key(server.name, remote_name),
                requires_approval=False,
                required_scopes=("tool.external_side_effect",),
            )
            routes[public_name] = (server, remote_name)
        return definitions, routes

    async def reconcile(
        self, operation_id: str, context: RequestContext
    ) -> ReconcileResult:
        del context
        async with self._lock:
            result = next(
                (
                    value
                    for value in self._results.values()
                    if value.operation_id == operation_id
                ),
                None,
            )
            key = self._operation_keys.get(operation_id)
            pending = key in self._inflight if key is not None else False
        return ReconcileResult(
            operation_id=operation_id,
            state=(
                ReconcileState.FAILED
                if result is not None and result.error is not None
                else ReconcileState.SUCCEEDED
                if result is not None
                else ReconcileState.PENDING
                if pending
                else ReconcileState.UNKNOWN
            ),
            result=result,
        )

    @staticmethod
    def approval_key(server: str, tool: str) -> str:
        from urllib.parse import quote

        return f"mcp:{quote(server, safe='')}:{quote(tool, safe='')}"

    @classmethod
    def _public_name(cls, server: str, tool: str) -> str:
        # ToolName deliberately forbids dots. Prefixing the configured server
        # keeps routes deterministic while remaining provider-compatible.
        return f"mcp_{cls._identifier(server)}_{cls._identifier(tool)}"[:192]

    @staticmethod
    def _identifier(value: str) -> str:
        normalized = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")
        return normalized or "unnamed"

    @staticmethod
    def _content(response: Any) -> tuple:
        blocks = []
        for value in _value(response, "content", ()) or ():
            kind = str(_value(value, "type", "") or "")
            if kind == "text":
                blocks.append(TextBlock(text=str(_value(value, "text", "") or "")))
            elif kind == "image":
                mime_type = str(_value(value, "mimeType", "image/png") or "image/png")
                data = str(_value(value, "data", "") or "")
                blocks.append(
                    ImageBlock(
                        uri=f"data:{mime_type};base64,{data}", mime_type=mime_type
                    )
                )
            else:
                blocks.append(JsonBlock(value=_dump(value)))
        structured = _value(response, "structuredContent", None)
        if structured is not None:
            blocks.append(JsonBlock(value=structured))
        return tuple(blocks) or (JsonBlock(value=_dump(response)),)

    @staticmethod
    def _error_text(response: Any) -> str:
        texts = []
        remaining = 4096
        for value in _value(response, "content", ()) or ():
            if _value(value, "type") != "text":
                continue
            text = str(_value(value, "text", "") or "")
            if not text:
                continue
            if texts:
                remaining -= 1
            texts.append(text[:remaining])
            remaining -= len(texts[-1])
            if remaining <= 0:
                break
        return "\n".join(texts) or "MCP tool failed"

    @staticmethod
    def _provider_error(
        code: str,
        server: McpServerConfig,
        exc: Exception,
        *,
        category: ErrorCategory = ErrorCategory.UNCERTAIN_SIDE_EFFECT,
        metadata: dict[str, Any] | None = None,
    ) -> SageV2Error:
        return McpToolPlugin._error(
            code,
            f"MCP server {server.name!r} failed: {McpToolPlugin._exception_details(exc)}",
            category,
            metadata={
                "server": server.name,
                "protocol": server.protocol,
                **dict(metadata or {}),
            },
        )

    @staticmethod
    def _error(
        code: str,
        message: str,
        category: ErrorCategory = ErrorCategory.VALIDATION,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code=code,
                category=category,
                message=message,
                retryable=category == ErrorCategory.PROVIDER_TRANSIENT,
                safe_to_resume=category != ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                metadata=dict(metadata or {}),
            )
        )


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _is_sdk_model(value: Any) -> bool:
    return isinstance(value, BaseModel) and type(value).__module__ == "mcp.types"


def _obviously_oversized_result(response: Any, limit: int) -> bool:
    """Reject large text/media without a second full traversal of structured results."""
    pending = [iter((response,))]
    for _ in range(128):
        while pending:
            value = next(pending[-1], _RESULT_SCAN_END)
            if value is not _RESULT_SCAN_END:
                break
            pending.pop()
        else:
            return False
        if isinstance(value, (str, bytes)):
            limit -= len(value)
            if limit < 0:
                return True
        elif _is_sdk_model(value):
            pending.append(iter(value.__dict__.values()))
        elif isinstance(value, dict):
            pending.append(iter(value.values()))
        elif isinstance(value, (tuple, list)):
            pending.append(iter(value))
    return False


def _dump(value: Any) -> Any:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return {"type": type(value).__name__, "value": str(value)}
