"""Floo remote sandbox provider backed by the ``floo-sandbox`` Python SDK.

Floo (https://getfloo.com) runs isolated code-execution sandboxes: a sandbox's
files live in a workspace that needs no machine, and a micro-VM attaches only
while a command runs. This provider mirrors the Cube provider's shape: compute
is removed at the end of a Run, snapshot/suspend are not advertised, and the
Sage network port is not implemented because Floo network policy is egress
policy inside the sandbox, not a host-side HTTP proxy.

The SDK is synchronous with ``.aio`` variants; every blocking SDK call here is
made with ``asyncio.to_thread`` so the Sage event loop is never held. The SDK
itself (floo-sandbox 0.2.0, read from PyPI) reads its API key from the
``FLOO_API_KEY`` environment variable; Sage hosts configure the key through
this provider's ``api_key`` config (sourced from ``FLOO_KEY`` by the host, see
registrations.py), and the provider hands it to the SDK under its own name.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import os
import posixpath
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sagents.v2.contracts.common import new_id, utc_now
from sagents.v2.runtime.execution.sandbox.contracts import (
    MUTATING_FILE_OPERATIONS,
    FileOperation,
    FileStat,
    FileSystemMode,
    IsolationLevel,
    NetworkMode,
    ProcessCapabilities,
    ResourceLimitCapabilities,
    SandboxCapabilities,
    SandboxRef,
    SandboxReleaseDisposition,
    SandboxReleaseReceipt,
    SandboxSnapshot,
    SandboxState,
    TerminateMode,
)
from sagents.v2.runtime.execution.sandbox.grants import grant_payload
from sagents.v2.runtime.execution.sandbox.plugins._shared.admission import (
    validate_resource_support,
)


def _sdk():
    try:
        return importlib.import_module("floo_sandbox")
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Floo execution requires the optional dependency: install '.[floo]'"
        ) from exc


def _create_sandbox(api_key: str | None, app_name: str, **options):
    if api_key:
        os.environ["FLOO_API_KEY"] = api_key
    sdk = _sdk()
    app = sdk.App.lookup(app_name, create_if_missing=True)
    return sdk.Sandbox.create(app=app, **options)


def _run_process(sandbox, request, *, timeout: float, max_output_bytes: int):
    started = time.monotonic()
    process = sandbox.exec(
        *request.argv,
        text=False,
        workdir=request.cwd,
        env=dict(request.env),
        timeout=int(timeout),
    )
    exit_code = process.wait()
    stdout = process.stdout.read() or b""
    stderr = process.stderr.read() or b""
    truncated = len(stdout) + len(stderr) > max_output_bytes
    if truncated:
        stdout = stdout[:max_output_bytes]
        stderr = stderr[: max(0, max_output_bytes - len(stdout))]
    return exit_code, stdout, stderr, truncated, time.monotonic() - started


@dataclass
class _FlooRow:
    ref: SandboxRef
    spec: Any
    sandbox: Any
    created_at: datetime
    updated_at: datetime
    state: SandboxState = SandboxState.READY
    revision: int = 0
    attached_clients: int = 1
    process_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(1)
    )


class _FlooFiles:
    def __init__(self, provider, row):
        self.provider, self.row = provider, row

    def normalize_path(self, path: str) -> str:
        return self.provider._normalize_path(path, self.row.spec)

    async def _stat_info(self, path: str):
        return await asyncio.to_thread(self.row.sandbox.filesystem.stat, path)

    async def read_bytes(self, path, *, intent, grant):
        self.provider._authorize(self.row, FileOperation.READ, path, intent, grant)
        wire = self.normalize_path(path)
        return await asyncio.to_thread(self.row.sandbox.filesystem.read_bytes, wire)

    async def write_bytes(self, path, content, *, intent, grant, overwrite=True):
        try:
            operation = FileOperation(intent.operation)
        except ValueError as exc:
            raise PermissionError("write requires a create or write grant") from exc
        if operation not in {FileOperation.CREATE, FileOperation.WRITE}:
            raise PermissionError("write requires a create or write grant")
        self.provider._authorize(self.row, operation, path, intent, grant)
        wire = self.normalize_path(path)
        try:
            await self._stat_info(wire)
            exists = True
        except FileNotFoundError:
            exists = False
        if operation == FileOperation.CREATE and exists:
            raise FileExistsError(path)
        if exists and not overwrite:
            raise FileExistsError(path)
        policy = self.row.spec.filesystem
        if policy.max_file_bytes is not None and len(content) > policy.max_file_bytes:
            raise OverflowError("file exceeds max_file_bytes")
        await asyncio.to_thread(
            self.row.sandbox.filesystem.write_bytes, bytes(content), wire
        )
        self.row.revision += 1
        self.row.updated_at = utc_now()
        info = await self._stat_info(wire)
        return self.provider._file_stat(wire, info)

    async def delete(self, path, *, intent, grant):
        self.provider._authorize(self.row, FileOperation.DELETE, path, intent, grant)
        wire = self.normalize_path(path)
        await asyncio.to_thread(self.row.sandbox.filesystem.remove, wire)
        self.row.revision += 1
        self.row.updated_at = utc_now()

    async def stat(self, path, *, intent, grant):
        self.provider._authorize(self.row, FileOperation.READ, path, intent, grant)
        wire = self.normalize_path(path)
        return self.provider._file_stat(wire, await self._stat_info(wire))

    async def list_paths(self, path, *, intent, grant):
        self.provider._authorize(self.row, FileOperation.LIST, path, intent, grant)
        wire = self.normalize_path(path)
        entries = await asyncio.to_thread(self._walk, wire)
        return tuple(entries)

    def _walk(self, wire: str):
        filesystem = self.row.sandbox.filesystem
        results = []
        for info in filesystem.list_files(wire):
            results.append(self.provider._file_stat(info.path, info))
            if info.is_directory if hasattr(info, "is_directory") else info.type.name == "DIRECTORY":
                results.extend(self._walk(info.path))
        return results

    async def scan_paths(self, path, *, intent, grant, max_entries, excluded_dirs):
        from sagents.v2.runtime.execution.sandbox.contracts import FileScanEntry

        stats = await self.list_paths(path, intent=intent, grant=grant)
        values = []
        for index, stat in enumerate(stats):
            if index >= max_entries:
                raise OverflowError("workspace scan exceeds max_entries")
            parts = stat.path.strip("/").split("/")
            if any(part.startswith(".") for part in parts):
                continue
            if any(part in excluded_dirs for part in parts[:-1]):
                continue
            if stat.is_file:
                values.append(
                    FileScanEntry(path=stat.path, size=stat.size, version=str(stat.size))
                )
        return tuple(sorted(values, key=lambda entry: entry.path))


class _FlooProcess:
    def __init__(self, provider, row):
        self.provider, self.row = provider, row

    @asynccontextmanager
    async def open_process(self, request, *, intent, grant):
        raise RuntimeError("Floo provider does not support interactive stdio processes")
        yield  # pragma: no cover

    async def run(self, request, *, intent, grant):
        self.provider._verify(self.row, "process.run", intent, grant)
        policy = self.row.spec.process
        if not policy.enabled:
            raise PermissionError("process execution is disabled")
        if (
            intent.argv != request.argv
            or intent.executable != request.argv[0]
            or intent.path != request.cwd
            or intent.metadata.get("process_request_digest") != request.digest()
        ):
            raise PermissionError("process request does not match signed intent")
        if request.stdin is not None:
            raise ValueError("Floo provider does not support stdin for commands")
        if policy.allowed_executables and request.argv[0] not in policy.allowed_executables:
            raise PermissionError("executable is not allowed")
        if request.argv[0] in {"sh", "bash"} and not policy.allow_shell:
            raise PermissionError("shell execution is disabled")
        if set(request.env) - set(policy.allowed_env_names):
            raise PermissionError("environment variable is not allowed")
        cwd = self.provider._normalize_path(request.cwd, self.row.spec)
        timeout = min(request.timeout_seconds or 300, policy.max_wall_time_seconds or 300)
        async with self.row.process_slots:
            if self.row.state != SandboxState.READY:
                raise PermissionError("sandbox is not ready")
            exit_code, stdout, stderr, truncated, duration = await asyncio.to_thread(
                _run_process,
                self.row.sandbox,
                request,
                timeout=timeout,
                max_output_bytes=policy.max_output_bytes,
            )
        from sagents.v2.runtime.execution.sandbox.contracts import ProcessResult

        return ProcessResult(
            process_id=new_id("process"),
            argv=request.argv,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=exit_code == -1,
            duration_seconds=duration,
            truncated=truncated,
        )


class _FlooNoNetwork:
    async def request(self, request, *, intent, grant):
        raise PermissionError(
            "Floo network policy is enforced inside the sandbox; "
            "the host-side network port is not implemented"
        )


class _FlooHandle:
    def __init__(self, provider, row):
        self.provider, self.ref = provider, row.ref
        self.workspace_identity = "floo:" + row.ref.sandbox_id
        self.filesystem = _FlooFiles(provider, row)
        self.process = _FlooProcess(provider, row)
        self.network = _FlooNoNetwork()
        self._closed = False

    async def status(self):
        return await self.provider.inspect(self.ref)

    async def suspend(self):
        raise RuntimeError("Floo provider does not support snapshots")

    async def close(self):
        if not self._closed:
            row = self.provider._row(self.ref)
            row.attached_clients = max(0, row.attached_clients - 1)
            self._closed = True

    async def destroy(self):
        await self.provider.terminate(self.ref, TerminateMode.FORCE)
        await self.close()


class FlooSandboxProvider:
    """Provision Floo sandboxes with honestly reported capabilities."""

    plugin_id = "sage.sandbox.floo"
    provider_id = plugin_id
    provider_version = "3.0.0"
    name = "Floo sandbox provider"
    description = "Remote Floo sandbox execution with workspace files and micro-VM commands."

    def __init__(
        self,
        verification_key: bytes,
        *,
        api_key: str | None = None,
        app_name: str = "sage-sandbox",
    ) -> None:
        self.verification_key = verification_key
        self.api_key = api_key or os.environ.get("FLOO_KEY")
        self.app_name = app_name
        self._rows: dict[str, _FlooRow] = {}
        self._used_nonces: dict[str, datetime] = {}
        self._receipts: dict[tuple[str, str], SandboxReleaseReceipt] = {}

    async def capabilities(self):
        return SandboxCapabilities(
            isolation_level=IsolationLevel.REMOTE_MANAGED,
            os="linux",
            architectures=("native",),
            filesystem_modes=frozenset({FileSystemMode.WORKSPACE}),
            network_modes=frozenset(
                {NetworkMode.NONE, NetworkMode.ALLOWLIST, NetworkMode.UNRESTRICTED}
            ),
            process=ProcessCapabilities(
                available=True, supports_argv=True, supports_shell=True,
                supports_stdio=False,
            ),
            resources=ResourceLimitCapabilities(cpu=True, memory=True, wall_time=True),
            supports_background_jobs=False,
            supports_suspend=False,
            supports_snapshot=False,
            supports_reconnect=False,
            supports_secret_injection=False,
            supported_release_dispositions=frozenset(
                {SandboxReleaseDisposition.DETACH, SandboxReleaseDisposition.TERMINATE}
            ),
            supports_terminal_purge=True,
        )

    async def provision(self, spec, context, *, run_id):
        validate_resource_support(spec, await self.capabilities())
        if spec.workspace_root != "/workspace" or spec.filesystem_mode != FileSystemMode.WORKSPACE:
            raise ValueError("Floo sandbox requires /workspace and workspace mode")
        if spec.mounts:
            raise ValueError("Floo provider does not support spec mounts")
        if spec.network.mode not in {
            NetworkMode.NONE, NetworkMode.ALLOWLIST, NetworkMode.UNRESTRICTED,
        }:
            raise ValueError("Floo sandbox supports none/allowlist/unrestricted network")
        if spec.process.allow_background_jobs:
            raise ValueError("Floo SDK cannot enforce background jobs")
        options: dict[str, Any] = {
            "timeout": spec.lifecycle.idle_ttl_seconds
            or spec.lifecycle.max_lifetime_seconds
            or 300,
        }
        if spec.network.mode == NetworkMode.NONE:
            options["block_network"] = True
        elif spec.network.mode == NetworkMode.ALLOWLIST:
            options["outbound_domain_allowlist"] = list(spec.network.allowed_hosts)
        sandbox = await asyncio.to_thread(
            _create_sandbox, self.api_key, self.app_name, **options
        )
        now = utc_now()
        ref = SandboxRef(
            sandbox_id=str(sandbox.object_id),
            provider_id=self.provider_id,
            provider_version=self.provider_version,
            tenant_id=context.actor.tenant_id,
            owner_run_id=run_id,
            spec_hash=spec.spec_hash,
            policy_hash=spec.policy_hash,
        )
        row = _FlooRow(
            ref, spec, sandbox, now, now,
            process_slots=asyncio.Semaphore(spec.process.max_processes),
        )
        self._rows[ref.sandbox_id] = row
        return _FlooHandle(self, row)

    async def attach(self, ref, context):
        row = self._row(ref)
        if ref.tenant_id != context.actor.tenant_id or row.state != SandboxState.READY:
            raise PermissionError("sandbox is unavailable to this tenant")
        row.attached_clients += 1
        return _FlooHandle(self, row)

    async def inspect(self, ref):
        row = self._row(ref)
        return SandboxSnapshot(
            ref=ref, state=row.state, revision=row.revision,
            created_at=row.created_at, updated_at=row.updated_at,
            attached_clients=row.attached_clients,
        )

    async def snapshot(self, ref):
        raise RuntimeError("Floo provider does not support snapshots")

    async def restore(self, checkpoint, context):
        raise RuntimeError("Floo provider does not support snapshots")

    async def release(self, request, context):
        row = self._row(request.ref)
        if row.ref.tenant_id != context.actor.tenant_id:
            raise PermissionError("tenant does not own sandbox")
        key = (request.ref.sandbox_id, request.idempotency_key)
        previous = self._receipts.get(key)
        if previous:
            return previous.model_copy(update={"duplicate": True})
        if request.expected_revision != row.revision:
            raise RuntimeError("sandbox revision does not match release request")
        if request.disposition == SandboxReleaseDisposition.SNAPSHOT_AND_TERMINATE:
            raise RuntimeError("Floo provider does not support snapshots")
        if request.disposition == SandboxReleaseDisposition.TERMINATE:
            await self.terminate(request.ref, TerminateMode.FORCE)
        receipt = SandboxReleaseReceipt(
            ref=request.ref, disposition=request.disposition, state=row.state,
            compute_released=row.state == SandboxState.TERMINATED,
            released_at=utc_now(),
        )
        self._receipts[key] = receipt
        return receipt

    async def terminate(self, ref, mode):
        row = self._row(ref)
        if row.state == SandboxState.TERMINATED:
            return
        await asyncio.to_thread(row.sandbox.terminate)
        row.state = SandboxState.TERMINATED
        row.revision += 1
        row.updated_at = utc_now()

    async def purge_terminated(self, ref):
        row = self._row(ref)
        if row.state != SandboxState.TERMINATED or row.attached_clients:
            raise RuntimeError("only detached terminated sandboxes can be purged")
        self._rows.pop(ref.sandbox_id)
        now = utc_now()
        self._used_nonces = {
            nonce: expiry for nonce, expiry in self._used_nonces.items() if expiry > now
        }
        self._receipts = {
            key: value for key, value in self._receipts.items() if key[0] != ref.sandbox_id
        }

    def _row(self, ref):
        row = self._rows.get(ref.sandbox_id)
        if row is None or row.ref != ref:
            raise ValueError("sandbox reference is unknown")
        return row

    def _verify(self, row, operation, intent, grant):
        expected = hmac.new(
            self.verification_key, grant_payload(grant), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, grant.signature):
            raise PermissionError("sandbox grant signature is invalid")
        now = utc_now()
        self._used_nonces = {
            nonce: expiry for nonce, expiry in self._used_nonces.items() if expiry > now
        }
        if grant.expires_at <= now or grant.nonce in self._used_nonces or row.state != SandboxState.READY:
            raise PermissionError("sandbox grant is expired, used or sandbox is unavailable")
        if (
            intent.operation != operation
            or intent.sandbox_id != row.ref.sandbox_id
            or intent.run_id != row.ref.owner_run_id
            or grant.run_id != intent.run_id
            or grant.tool_call_id != intent.tool_call_id
            or grant.sandbox_id != row.ref.sandbox_id
            or grant.spec_hash != row.ref.spec_hash
            or grant.policy_hash != row.ref.policy_hash
            or grant.tenant_id != row.ref.tenant_id
            or grant.operation_digest != intent.digest()
            or operation not in grant.allowed_operations
        ):
            raise PermissionError("sandbox grant does not match operation")
        if grant.single_use:
            self._used_nonces[grant.nonce] = grant.expires_at

    def _authorize(self, row, operation, path, intent, grant):
        self._verify(row, operation.value, intent, grant)
        if intent.path != path or operation not in row.spec.filesystem.allowed_operations:
            raise PermissionError("file operation does not match signed intent or policy")
        wire = self._normalize_path(path, row.spec)
        if not any(
            wire == root or wire.startswith(root.rstrip("/") + "/")
            for root in row.spec.filesystem.allowed_roots
        ):
            raise PermissionError("path is outside allowed roots")
        if operation in MUTATING_FILE_OPERATIONS:
            relative = wire[len(posixpath.normpath(row.spec.workspace_root).rstrip("/")) + 1:]
            protected = row.spec.filesystem.protected_path_for(relative)
            if protected is not None:
                raise PermissionError(f"path is protected by sandbox policy ({protected})")

    @staticmethod
    def _normalize_path(path: str, spec) -> str:
        if not isinstance(path, str) or "\x00" in path or "\\" in path:
            raise ValueError("invalid workspace path")
        root = posixpath.normpath(spec.workspace_root)
        candidate = path if path.startswith("/") else posixpath.join(root, path)
        normalized = posixpath.normpath(candidate)
        if normalized != root and not normalized.startswith(root.rstrip("/") + "/"):
            raise PermissionError("path escapes workspace")
        return normalized

    @staticmethod
    def _file_stat(path: str, info) -> FileStat:
        is_directory = getattr(info, "is_directory", None)
        if is_directory is None:
            is_directory = getattr(info.type, "name", "") == "DIRECTORY"
        return FileStat(
            path=path,
            size=int(getattr(info, "size", 0)),
            is_file=not is_directory,
            is_directory=bool(is_directory),
        )
