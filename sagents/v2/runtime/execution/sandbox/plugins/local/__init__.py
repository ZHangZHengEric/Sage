"""Native local workspace provider with mandatory platform execution isolation.

Linux uses bubblewrap, cgroup v2 and enforced XFS project quotas. macOS uses
Seatbelt plus explicitly best-effort aggregate resource supervision.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import stat
import signal
import subprocess
import shutil
import shlex
import time
import sys
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from .support.accounting import WorkspaceAccounting, workspace_accounting

if TYPE_CHECKING:
    from .support.resources import LocalResourceBoundary

from sagents.v2.concurrency import bounded_to_thread, settle_operation
from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.contracts.common import new_id, utc_now
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.runtime.execution.sandbox.plugins._shared.read_only_shell import (
    parse_read_only_shell_command,
    read_only_process_command,
)
from sagents.v2.runtime.execution.sandbox.grants import grant_payload
from sagents.v2.runtime.execution.sandbox.contracts import (
    MUTATING_FILE_OPERATIONS,
    FileOperation,
    FileStat,
    FileSystemMode,
    IsolationLevel,
    NetworkMode,
    ProcessCapabilities,
    ProcessRequest,
    ProcessResult,
    ResolvedSandboxSpec,
    ResourceLimitCapabilities,
    SandboxCapabilities,
    SandboxCheckpointRef,
    SandboxRef,
    SandboxReleaseDisposition,
    SandboxReleaseReceipt,
    SandboxReleaseRequest,
    SandboxSnapshot,
    SandboxState,
    TerminateMode,
)


_LOGGER = get_logger(__name__)


# 只读模式下 git 段的加固：命令行 -c 覆盖仓库/全局配置里能启动外部程序的项，
# 环境变量再关掉全局/系统配置与终端提示。仍不是安全边界，只是把已知入口关掉。
_READ_ONLY_GIT_OPTIONS: tuple[str, ...] = tuple(
    option
    for setting in (
        "core.fsmonitor=false",
        "core.hooksPath=/dev/null",
        "core.pager=cat",
        "core.editor=true",
        "core.sshCommand=false",
        "diff.external=",
        "gpg.program=false",
        "gpg.ssh.program=false",
        "protocol.allow=never",
    )
    for option in ("-c", setting)
)
_READ_ONLY_GIT_DIFF_COMMANDS = frozenset({"diff", "log", "show"})
_READ_ONLY_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
}


def _read_only_stages(argv: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    return parse_read_only_shell_command(read_only_process_command(argv))


def _harden_read_only_stage(stage: tuple[str, ...]) -> tuple[str, ...]:
    if stage[0] != "git":
        return stage
    hardened = ("git", *_READ_ONLY_GIT_OPTIONS, *stage[1:])
    if len(stage) > 1 and stage[1] in _READ_ONLY_GIT_DIFF_COMMANDS:
        # textconv / external diff drivers come from .gitattributes plus repo
        # config; the diff-family commands accept explicit opt-outs.
        hardened = (*hardened, "--no-textconv", "--no-ext-diff")
    return hardened


def _configured_read_paths(
    read_paths: tuple[str, ...] | list[str] | None,
) -> tuple[str, ...]:
    if read_paths is None:
        return ()
    if isinstance(read_paths, str):
        raise ValueError("read_paths must be a list of absolute directories")
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in read_paths:
        path = str(raw or "").strip()
        if not path or "\x00" in path or path == "/" or not os.path.isabs(path):
            raise ValueError(
                "read_paths must contain absolute, non-root directories"
            )
        if path in seen:
            continue
        seen.add(path)
        normalized.append(path)
    return tuple(normalized)


@dataclass
class _LocalRow:
    ref: SandboxRef
    spec: ResolvedSandboxSpec
    root: Path
    state: SandboxState
    created_at: datetime
    updated_at: datetime
    failure: RuntimeErrorInfo | None = None
    recovery_attempts: int = 0
    terminating: bool = False
    recovery_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    revision: int = 0
    attached_clients: int = 1
    accounting: WorkspaceAccounting = field(kw_only=True)
    observed: dict[Path, str] = field(default_factory=dict)
    process_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(1)
    )
    boundary: LocalResourceBoundary = field(init=False)
    active_tasks: set = field(default_factory=set)
    queued_tasks: set = field(default_factory=set)
    # One physical boundary, with a separately revocable signed lease per Run.
    resource: _LocalRow = field(init=False)
    members: dict = field(default_factory=dict)
    issued_runs: set = field(default_factory=set)
    lease_terminated: bool = False
    lease_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class _LocalFileSystem:
    def __init__(self, provider: "LocalWorkspaceSandboxProvider", row: _LocalRow):
        self.provider = provider
        self.row = row
        self.watch_root = row.root
        self.index_file_limit = min(row.spec.filesystem.max_file_bytes or row.spec.resources.memory_mb * 1024**2,
                                    row.spec.resources.memory_mb * 1024**2)

    def normalize_path(self, path: str) -> str:
        return self.provider._wire_path(self.row, path)

    def open_media(self, path, *, intent, grant):
        """Authorize a read without loading or hashing the entire workspace file."""
        from .support import files

        candidate = self.provider._authorize(
            self.row, FileOperation.READ, path, intent, grant
        )
        return files.open_media(
            self.row.root, candidate.relative_to(self.row.root),
            self.row.spec.filesystem.max_file_bytes,
        )

    async def read_bytes(self, path, *, intent, grant):
        try:
            candidate = self.provider._authorize(
                self.row, FileOperation.READ, path, intent, grant
            )
        except FileNotFoundError:
            self.row.observed.pop(self.provider._path(self.row, path), None)
            raise
        from sagents.v2.runtime.execution.sandbox.plugins.local.support import files as local_files

        limit = min(
            self.row.spec.filesystem.max_file_bytes
            or self.row.spec.resources.memory_mb * 1024**2,
            self.row.spec.resources.memory_mb * 1024**2,
        )
        relative = candidate.relative_to(self.row.root)
        accounting = self.row.accounting
        await accounting.wait_for_writer(accounting.path_key(relative))
        self.provider._require_ready(self.row, operation=FileOperation.READ.value)
        content, version = await asyncio.to_thread(
            local_files.read_versioned, self.row.root, relative, limit
        )
        self.row.observed[candidate] = version
        return content

    async def _apply_mutation(self, path, candidate, operation, *args, **kwargs):
        # The caller holds the path reservation. Settle both the worker and its
        # successful change notification before propagating cancellation.
        result = await asyncio.to_thread(operation, *args, **kwargs)
        if self.row.observed.get(candidate) == kwargs.get("expected"):
            self.row.observed.pop(candidate, None)
        self.row.revision += 1
        self.row.updated_at = utc_now()
        if callback := getattr(self, "on_workspace_change", None):
            callback(path)
        return result

    async def write_bytes(self, path, content, *, intent, grant, overwrite=True):
        create_only = not overwrite and intent.operation == FileOperation.CREATE.value
        exists = not create_only and self.provider._path(self.row, path).exists()
        operation = FileOperation.WRITE if exists else FileOperation.CREATE
        candidate = self.provider._authorize(self.row, operation, path, intent, grant)
        if candidate.exists() and not overwrite:
            raise FileExistsError(path)
        policy = self.row.spec.filesystem
        if policy.max_file_bytes is not None and len(content) > policy.max_file_bytes:
            raise ValueError("file exceeds max_file_bytes")
        accounting = self.row.accounting
        from .support import files as local_files

        expected = self.row.observed.get(candidate)
        if expected is not None and operation == FileOperation.CREATE:
            raise local_files.conflict()
        total_limit = min(
            policy.max_total_bytes or self.row.spec.resources.disk_mb * 1024**2,
            self.row.spec.resources.disk_mb * 1024**2,
        )
        measure = self.row.boundary.measure_disk_bytes
        if operation == FileOperation.WRITE:
            measure = partial(measure, exclude=candidate)
        relative = candidate.relative_to(self.row.root)
        key = accounting.path_key(relative)
        started = time.monotonic()
        async with accounting.reserve(
            key, len(content), total_limit, measure,
            file_limit=policy.max_file_bytes or self.index_file_limit,
        ) as acquired:
            checked = time.monotonic()
            self.provider._require_ready(self.row, operation=operation.value)
            if operation == FileOperation.CREATE and candidate.exists():
                raise FileExistsError(path)
            # The reservation belongs to the worker until its I/O settles.
            content_hash = await settle_operation(self._apply_mutation(
                path, candidate, local_files.write,
                self.row.root,
                candidate.relative_to(self.row.root),
                bytes(content),
                expected=expected, create=operation == FileOperation.CREATE,
                uid=self.row.boundary.execution_uid,
                gid=self.row.boundary.execution_gid,
            ))
            result = FileStat(
                path=self.row.boundary.paths.wire_path(candidate), size=len(content),
                is_file=True, is_directory=False, content_hash=content_hash,
            )
        finished = time.monotonic()
        if finished - started >= 0.25:
            _LOGGER.info(
                event="sandbox.workspace.slow_write", message="Slow local workspace write",
                run_id=self.row.ref.owner_run_id, tool_call_id=intent.tool_call_id,
                attributes={
                    "lock_wait_ms": round((acquired - started) * 1000),
                    "quota_check_ms": round((checked - acquired) * 1000),
                    "write_ms": round((finished - checked) * 1000),
                    "size_bytes": len(content),
                },
            )
        return result

    async def delete(self, path, *, intent, grant):
        candidate = self.provider._authorize(
            self.row, FileOperation.DELETE, path, intent, grant
        )
        accounting = self.row.accounting
        expected = self.row.observed.get(candidate)
        async with accounting.lock:
            await accounting.drain()
            self.provider._require_ready(self.row, operation=FileOperation.DELETE.value)
            from .support import files as local_files

            await settle_operation(self._apply_mutation(
                path, candidate, local_files.delete, self.row.root, candidate.relative_to(self.row.root),
                expected=expected,
            ))

    async def stat(self, path, *, intent, grant):
        candidate = self.provider._authorize(
            self.row, FileOperation.READ, path, intent, grant
        )
        return await bounded_to_thread("workspace-scan", partial(self.provider._stat, self.row, candidate))

    async def stat_metadata(self, path, *, intent, grant):
        candidate = self.provider._authorize(
            self.row, FileOperation.READ, path, intent, grant
        )
        return self.provider._stat(self.row, candidate, hash_content=False)

    async def list_paths(self, path, *, intent, grant):
        entries, truncated = await self.list_directory(
            path, depth=None, include_hidden=True, intent=intent, grant=grant, reject_hardlinks=True,
        )
        if truncated:
            raise OverflowError("workspace directory scan exceeded its budget")
        return entries

    async def list_directory(
        self, path, *, depth, include_hidden, intent, grant,
        max_items_per_dir=None, reject_hardlinks=False,
    ):
        values, truncated = await self._workspace_entries(
            path, intent=intent, grant=grant, depth=depth, include_hidden=include_hidden,
            max_items_per_dir=max_items_per_dir, reject_hardlinks=reject_hardlinks,
        )
        return tuple(
            FileStat(path=name, size=size or 0, is_file=size is not None, is_directory=size is None)
            for name, size in values
        ), truncated

    async def glob_paths(self, path, pattern, *, limit, intent, grant):
        values, truncated = await self._workspace_entries(
            path, intent=intent, grant=grant, pattern=pattern, limit=limit,
        )
        return [name for name, _ in values], truncated

    async def _workspace_entries(self, path, *, intent, grant, **options):
        from .support import files

        candidate = self.provider._authorize(self.row, FileOperation.LIST, path, intent, grant)
        root = self.row.root
        paths = self.row.boundary.paths
        cancelled = Event()
        try:
            return await bounded_to_thread(
                "workspace-scan",
                partial(
                    files.workspace_entries, root, candidate.relative_to(root), wire_path=paths.wire_path,
                    cancelled=cancelled,
                    **options,
                ),
            )
        finally:
            cancelled.set()

    def authorize_index(self, path, operation, *, intent, grant, size=0, version=None):
        # stat() computes a content hash. Cached snippets only need the signed
        # policy check and no-follow identity check, never a body read.
        candidate = self.provider._authorize(self.row, operation, path, intent, grant)
        if size > self.index_file_limit:
            return False
        if version is not None:
            from .support import files
            return files.metadata(self.row.root, candidate.relative_to(self.row.root)) == (size, version)
        return True

    async def index_entry(self, path, *, intent, grant):
        from sagents.v2.runtime.execution.sandbox.contracts import FileScanEntry
        from .support import files
        candidate = self.provider._authorize(self.row, FileOperation.READ, path, intent, grant)
        size, version = await asyncio.to_thread(files.metadata, self.row.root, candidate.relative_to(self.row.root))
        return FileScanEntry(path=path, size=size, version=version)

    async def scan_paths(self, path, *, intent, grant, max_entries, excluded_dirs, filenames=None):
        from sagents.v2.runtime.execution.sandbox.contracts import FileScanEntry
        from .support import files
        from .support.paths import LocalSandboxPaths

        candidate = self.provider._authorize(self.row, FileOperation.LIST, path, intent, grant)
        values = await asyncio.to_thread(
            files.scan, self.row.root, candidate.relative_to(self.row.root),
            max_entries=max_entries, excluded_dirs=excluded_dirs, filenames=filenames,
        )
        paths = LocalSandboxPaths(self.row.root, self.row.spec.workspace_root, sys.platform)
        return tuple(FileScanEntry(path=paths.wire_path(self.row.root / relative), size=size, version=version)
                     for relative, size, version in values)


class _LocalProcessStream:
    def __init__(self, process, output_limit, input_limit):
        self.process = process
        self.output_limit = output_limit
        self.input_limit = input_limit
        self.output_bytes = 0
        self.input_bytes = 0

    async def write_stdin(self, data: bytes):
        self.input_bytes += len(data)
        if self.input_bytes > self.input_limit:
            raise ValueError("interactive stdin exceeds sandbox limit")
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def close_stdin(self):
        self.process.stdin.close()

    async def _read(self, stream, max_bytes):
        if max_bytes <= 0:
            raise ValueError("stream read size must be positive")
        data = await stream.read(min(max_bytes, 65536))
        self.output_bytes += len(data)
        if self.output_bytes > self.output_limit:
            raise ValueError("interactive output exceeds sandbox limit")
        return data

    async def read_stdout(self, max_bytes=65536):
        return await self._read(self.process.stdout, max_bytes)

    async def read_stderr(self, max_bytes=65536):
        return await self._read(self.process.stderr, max_bytes)

    async def wait(self):
        return await self.process.wait()


class _LocalProcessRuntime:
    _TERMINATE_GRACE_SECONDS = 2.0
    _PIPE_DRAIN_GRACE_SECONDS = 1.0

    def __init__(self, provider: "LocalWorkspaceSandboxProvider", row: _LocalRow):
        self.provider = provider
        self.row = row

    def _prepare(self, request, intent, grant):
        self.provider._verify(self.row, "process.run", intent, grant, check_ready=False)
        if (
            intent.executable != request.argv[0]
            or intent.argv != request.argv
            or intent.path != request.cwd
            or intent.metadata.get("process_request_digest") != request.digest()
        ):
            raise PermissionError("process request does not match the signed intent")
        policy = self.row.spec.process
        if not policy.enabled:
            raise PermissionError("process execution is disabled")
        if self.row.spec.filesystem.protected_paths and not policy.read_only:
            raise PermissionError("protected_paths require read-only process execution")
        if policy.read_only:
            stages = tuple(
                _harden_read_only_stage(stage)
                for stage in _read_only_stages(request.argv)
            )
        else:
            stages = (request.argv,)
        cwd = self.provider._path(self.row, request.cwd)
        if not cwd.is_dir():
            raise NotADirectoryError(request.cwd)
        unknown_env = set(request.env) - set(policy.allowed_env_names)
        if unknown_env:
            raise PermissionError(
                f"environment variables are not allowed: {sorted(unknown_env)}"
            )
        if any(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None or "\x00" in value
            for key, value in request.env.items()
        ):
            raise PermissionError("invalid environment variable")
        if (
            request.stdin is not None
            and len(request.stdin) > self.row.spec.resources.memory_mb * 1024**2
        ):
            raise ValueError("stdin exceeds sandbox memory limit")
        timeout = request.timeout_seconds or policy.max_wall_time_seconds or 300
        if policy.max_wall_time_seconds is not None and (
            timeout is None or timeout > policy.max_wall_time_seconds
        ):
            timeout = policy.max_wall_time_seconds
        inherited_env = {
            name: os.environ[name]
            for name in policy.allowed_env_names
            if name in os.environ
        }
        environment = {
            **inherited_env,
            "PATH": self.row.spec.metadata.get("tool_environment", {}).get(
                "command_path", self.provider.command_path,
            ),
            **request.env,
        }
        resolved = []
        for stage in stages:
            executable = stage[0]
            if (
                Path(executable).name in {"sh", "bash", "zsh", "dash", "ksh", "fish"}
                and not policy.allow_shell
            ):
                raise PermissionError("shell execution is disabled")
            if (
                policy.allowed_executables
                and executable not in policy.allowed_executables
            ):
                raise PermissionError(f"executable {executable!r} is not allowed")
            resolved_executable = shutil.which(executable, path=environment["PATH"])
            if resolved_executable is None:
                raise FileNotFoundError(executable)
            resolved.append((resolved_executable, *stage[1:]))
        if policy.read_only:
            # Only fully parsed argv stages enter this pipeline; quote every
            # argument and run the pipeline inside the OS read-only boundary.
            pipefail = request.argv[:4] == ("bash", "-o", "pipefail", "-c")
            resolved_executable = "/bin/bash" if pipefail else "/bin/sh"
            options = ("-o", "pipefail", "-c") if pipefail else ("-c",)
            arguments = (*options, " | ".join(shlex.join(stage) for stage in resolved))
        else:
            resolved_executable, *arguments = resolved[0]
        return resolved_executable, arguments, cwd, environment, timeout

    @asynccontextmanager
    async def _process_slot(self):
        task = asyncio.current_task()
        self.row.queued_tasks.add(task)
        try:
            queued = time.monotonic()
            async with self.row.process_slots:
                wait = time.monotonic() - queued
                if wait >= 0.1:
                    _LOGGER.info("sandbox.process.wait", "Process waited for a shared slot",
                        run_id=self.row.ref.owner_run_id, attributes={"wait_ms": round(wait * 1000)})
                self.row.queued_tasks.discard(task)
                with self.row.accounting.process():
                    yield
        finally:
            self.row.queued_tasks.discard(task)

    @asynccontextmanager
    async def open_process(self, request: ProcessRequest, *, intent, grant):
        executable, arguments, cwd, environment, timeout = self._prepare(request, intent, grant)
        await self.provider._recover_process(self.row)
        # Interactive servers have no implicit batch-command deadline. Explicit
        # request and sandbox policy limits are still enforced by _prepare.
        if request.timeout_seconds is None and self.row.spec.process.max_wall_time_seconds is None:
            timeout = None
        if self.row.spec.process.read_only:
            raise PermissionError("interactive processes require a writable process policy")
        if request.stdin is not None:
            raise ValueError("interactive stdin must be written through the stream")
        async with self._process_slot():
            self.provider._require_ready(self.row)
            task = asyncio.current_task()
            self.row.active_tasks.add(task)
            process = None
            job = None
            launch_fds = []
            try:
                command, job, launch_fds = self.row.boundary.command(executable, arguments, cwd, environment)
                process = await asyncio.create_subprocess_exec(
                    *command, cwd=cwd, env=environment,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, start_new_session=True,
                    pass_fds=tuple(launch_fds),
                )
                for fd in launch_fds:
                    os.close(fd)
                launch_fds = []
                self.row.boundary.started(process, job)
                async with asyncio.timeout(timeout):
                    yield _LocalProcessStream(process, self.row.spec.process.max_output_bytes,
                                              self.row.spec.resources.memory_mb * 1024**2)
            finally:
                try:
                    if process is not None:
                        await self._terminate_process_tree(process)
                        await self.row.boundary.finish(process)
                    elif job is not None:
                        await self.row.boundary.finish_job(job)
                finally:
                    for fd in launch_fds:
                        os.close(fd)
                    self.row.active_tasks.discard(task)

    async def run(self, request: ProcessRequest, *, intent, grant) -> ProcessResult:
        resolved_executable, arguments, cwd, environment, timeout = self._prepare(request, intent, grant)
        await self.provider._recover_process(self.row)
        policy = self.row.spec.process
        started = time.monotonic()
        async with self._process_slot():
            # Recheck after queueing: terminate may have run while we waited.
            self.provider._require_ready(self.row)
            task = asyncio.current_task()
            self.row.active_tasks.add(task)
            if policy.read_only:
                environment.update(_READ_ONLY_GIT_ENV)
            process = None
            job = None
            readers = ()
            launch_fds = []
            timed_out = False
            try:
                command, job, launch_fds = self.row.boundary.command(
                    resolved_executable, arguments, cwd, environment
                )
                process = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=cwd,
                    env=environment,
                    stdin=asyncio.subprocess.PIPE
                    if request.stdin is not None
                    else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    pass_fds=tuple(launch_fds),
                )
                for fd in launch_fds:
                    os.close(fd)
                launch_fds = []
                self.row.boundary.started(process, job)
                readers = (
                    asyncio.create_task(
                        self._read_bounded(process.stdout, policy.max_output_bytes)
                    ),
                    asyncio.create_task(
                        self._read_bounded(process.stderr, policy.max_output_bytes)
                    ),
                )

                async def communicate():
                    if process.stdin is not None:
                        try:
                            process.stdin.write(request.stdin or b"")
                            await process.stdin.drain()
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                        finally:
                            process.stdin.close()
                    await process.wait()

                try:
                    await asyncio.wait_for(communicate(), timeout=timeout)
                except TimeoutError:
                    timed_out = True
                    await self._terminate_process_tree(process)
                (
                    (stdout, stdout_overflow),
                    (stderr, stderr_overflow),
                ) = await self._finish_pipe_readers(process, *readers)
            except BaseException:
                if process is not None:
                    await self._terminate_process_tree(process)
                await self._cancel_pipe_readers(*readers)
                raise
            finally:
                try:
                    if process is not None:
                        # Reap even descendants that closed stdout or called setsid.
                        await self._terminate_process_tree(process)
                        await self.row.boundary.finish(process)
                    elif "job" in locals() and job is not None:
                        await self.row.boundary.finish_job(job)
                finally:
                    for fd in launch_fds:
                        os.close(fd)
                    self.row.active_tasks.discard(task)
        limit = policy.max_output_bytes
        truncated = (
            stdout_overflow or stderr_overflow or len(stdout) + len(stderr) > limit
        )
        stdout = stdout[:limit]
        stderr = stderr[: max(0, limit - len(stdout))]
        assert process is not None and process.returncode is not None
        returncode = process.returncode
        return ProcessResult(
            process_id=new_id("process"),
            argv=request.argv,
            exit_code=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            duration_seconds=time.monotonic() - started,
            truncated=truncated,
        )

    async def _terminate_process_tree(
        self, process: asyncio.subprocess.Process
    ) -> None:
        """Terminate the managed process and its POSIX descendants."""
        self.row.boundary.kill_job(process.pid)

        if os.name != "posix":
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(
                        process.wait(), timeout=self._TERMINATE_GRACE_SECONDS
                    )
                except TimeoutError:
                    process.kill()
                    await process.wait()
            return

        pgid = process.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        deadline = time.monotonic() + self._TERMINATE_GRACE_SECONDS
        while self._process_group_exists(pgid) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        if self._process_group_exists(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        if process.returncode is None:
            try:
                await asyncio.wait_for(
                    process.wait(), timeout=self._PIPE_DRAIN_GRACE_SECONDS
                )
            except TimeoutError:
                process.kill()
                await process.wait()

    async def _finish_pipe_readers(self, process, stdout_task, stderr_task):
        """Drain process output without allowing inherited pipes to hang."""

        readers = (stdout_task, stderr_task)
        _, pending = await asyncio.wait(readers, timeout=self._PIPE_DRAIN_GRACE_SECONDS)
        if pending:
            # The direct process exited but a descendant still owns a pipe.
            # Background jobs are not supported by this sandbox, so reap the
            # remaining process group before releasing the process slot.
            await self._terminate_process_tree(process)
            _, pending = await asyncio.wait(
                readers, timeout=self._PIPE_DRAIN_GRACE_SECONDS
            )
        if pending:
            for reader in pending:
                reader.cancel()
        results = await asyncio.gather(*readers, return_exceptions=True)
        normalized = []
        for result in results:
            if isinstance(result, tuple):
                normalized.append(result)
            else:
                normalized.append((b"", True))
        return tuple(normalized)

    @staticmethod
    async def _cancel_pipe_readers(*readers) -> None:
        for reader in readers:
            if not reader.done():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)

    @staticmethod
    def _process_group_exists(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    async def _read_bounded(stream, limit: int) -> tuple[bytes, bool]:
        """Drain a process pipe while retaining at most ``limit`` bytes."""

        kept = bytearray()
        overflow = False
        while True:
            chunk = await stream.read(64 * 1024)
            if not chunk:
                break
            remaining = limit - len(kept)
            if remaining > 0:
                kept.extend(chunk[:remaining])
            if len(chunk) > remaining:
                overflow = True
        return bytes(kept), overflow


class _LocalNetwork:
    def __init__(self, provider, row):
        self.provider = provider
        self.row = row

    async def request(self, request, *, intent, grant):
        from urllib.parse import urlsplit

        from .support.network import request_http

        policy = self.row.spec.network
        if policy.mode not in {NetworkMode.HTTP_REQUESTS, NetworkMode.PUBLIC_ONLY}:
            raise PermissionError("network access is disabled by local-workspace policy")
        parsed = urlsplit(request.url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if (
            intent.network_host != parsed.hostname
            or intent.network_port != port
            or intent.metadata.get("method") != request.method
            or intent.metadata.get("url") != request.url
        ):
            raise PermissionError("sandbox intent does not match the HTTP request")
        self.provider._verify(self.row, "network.request", intent, grant)
        try:
            return await request_http(request, policy)
        except PermissionError as exc:
            if policy.mode != NetworkMode.PUBLIC_ONLY:
                raise
            raise PermissionError(f"sandbox.network_access_denied: {exc}") from exc


class _LocalHandle:
    def __init__(self, provider: "LocalWorkspaceSandboxProvider", row: _LocalRow):
        self.provider = provider
        self.ref = row.ref
        self.workspace_identity = "local:" + str(row.root)
        self.filesystem = _LocalFileSystem(provider, row)
        self.process = _LocalProcessRuntime(provider, row)
        self.network = _LocalNetwork(provider, row)
        self._closed = False
        self._close_task = None

    def describe_environment(self):
        from sagents.v2.runtime.execution.sandbox.plugins.local.support.paths import LocalSandboxPaths

        row = self.filesystem.row
        result = LocalSandboxPaths(row.root, row.spec.workspace_root, sys.platform).describe()
        result["network_mode"] = row.spec.network.mode.value
        if row.spec.network.mode == NetworkMode.PUBLIC_ONLY:
            result["network_egress"] = "Public HTTP/HTTPS via HTTP_PROXY and HTTPS_PROXY. Direct sockets are blocked."
        result["process_read_only"] = row.spec.process.read_only
        result["resource_limits"] = row.spec.resources.model_dump(mode="json")
        result["sandbox_id"] = row.ref.sandbox_id
        result["lease_owner_run_id"] = row.ref.owner_run_id
        result["shared_instance"] = len(row.resource.members) > 1
        return result

    async def status(self):
        return await self.provider.inspect(self.ref)

    async def suspend(self):
        return await self.provider.snapshot(self.ref)

    async def share(self, *, run_id, context):
        if self._closed:
            raise RuntimeError("cannot share a closed sandbox lease")
        return await self.provider.share(self.ref, context, run_id=run_id)

    async def close(self):
        if self._close_task is not None and self._close_task.done() and not self._closed:
            self._close_task = None  # Retry a failed cleanup, not a released lease.
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._release_lease())
        await asyncio.shield(self._close_task)

    async def _release_lease(self):
        row = self.provider._row(self.ref)
        # Only the last handle for this Run releases its lease. Other Runs
        # keep the same physical boundary and their own active processes.
        row.attached_clients = max(0, row.attached_clients - 1)
        if row.attached_clients == 0:
            await self.provider.terminate(self.ref, TerminateMode.FORCE)
        self._closed = True
        self.provider._sweep_terminated()

    async def destroy(self):
        if self._closed:
            return
        await self.provider.terminate(self.ref, TerminateMode.FORCE)
        await self.close()


class LocalWorkspaceSandboxProvider:
    """Grant-enforcing local provider with platform-specific OS containment."""

    plugin_id = "sage.sandbox.local-workspace"
    name = "Local workspace sandbox provider"
    description = (
        "Isolates local execution with Linux cgroups/quotas or macOS Seatbelt."
    )
    provider_id = "sage.sandbox.local-workspace"
    provider_version = "3.0.0"

    def __init__(
        self,
        verification_key: bytes,
        *,
        clock: Callable[[], datetime] = utc_now,
        terminal_ttl_seconds: int = 86_400,
        max_retained_terminal_items: int = 1024,
        command_path: str | None = None,
        read_paths: tuple[str, ...] | list[str] | None = None,
        isolation_python: str | None = None,
        linux_cgroup_root: str | None = None,
        linux_quota_mount: str | None = None,
        linux_execution_uid: int | None = None,
        linux_execution_gid: int | None = None,
    ) -> None:
        if terminal_ttl_seconds < 1:
            raise ValueError("terminal_ttl_seconds must be positive")
        if max_retained_terminal_items < 0:
            raise ValueError("max_retained_terminal_items must be non-negative")
        if command_path is not None and (
            not command_path
            or "\x00" in command_path
            or any(not os.path.isabs(part) for part in command_path.split(os.pathsep))
        ):
            raise ValueError(
                "command_path must contain absolute, non-empty directories"
            )
        self.command_path = (
            command_path
            if command_path is not None
            else os.environ.get("PATH") or os.defpath
        )
        self.read_paths = _configured_read_paths(read_paths)
        self.isolation_python = isolation_python
        self.verification_key = verification_key
        self._clock = clock
        self._terminal_ttl = timedelta(seconds=terminal_ttl_seconds)
        self._max_retained_terminal = max_retained_terminal_items
        self._rows: dict[str, _LocalRow] = {}
        self._used_nonces: dict[str, str] = {}
        self._release_receipts: dict[tuple[str, str, str], SandboxReleaseReceipt] = {}
        self._boundary_options = dict(
            cgroup_root=linux_cgroup_root,
            quota_mount=linux_quota_mount,
            execution_uid=linux_execution_uid,
            execution_gid=linux_execution_gid,
            extra_read_paths=self.read_paths,
            isolation_python=isolation_python,
        )

    async def validate_runtime(self, *, forbidden_roots=()):
        """Validate the trusted helper without provisioning a Run sandbox."""
        import asyncio
        from sagents.v2.runtime.execution.sandbox.plugins.local.support.interpreter import inspect_isolation_python
        return await asyncio.to_thread(inspect_isolation_python, self.isolation_python,
                                       forbidden_roots=forbidden_roots)

    async def capabilities(self) -> SandboxCapabilities:
        # Kernel hard limits come from the delegated cgroup subtree and the XFS
        # project mount, which an administrator provides. A host without them
        # still isolates through bubblewrap but meters by sampling, exactly as
        # native macOS does, so it must not claim limits it cannot enforce —
        # admission refuses a spec that requires them rather than letting
        # provisioning discover it later.
        metered = sys.platform == "linux" and bool(
            self._boundary_options["cgroup_root"]
            and self._boundary_options["quota_mount"]
        )
        return SandboxCapabilities(
            isolation_level=IsolationLevel.PROCESS,
            os=os.name,
            architectures=("native",),
            filesystem_modes=frozenset({FileSystemMode.WORKSPACE}),
            network_modes=frozenset(
                {
                    NetworkMode.NONE,
                    NetworkMode.HTTP_REQUESTS,
                    NetworkMode.PUBLIC_ONLY,
                    NetworkMode.UNRESTRICTED,
                    NetworkMode.ALLOWLIST,
                    NetworkMode.PROXY,
                }
            ),
            process=ProcessCapabilities(
                available=sys.platform in {"darwin", "linux"},
                supports_argv=True,
                supports_stdio=True,
                supports_shell=True,
            ),
            resources=ResourceLimitCapabilities(
                wall_time=True,
                cpu=metered,
                memory=metered,
                disk=metered,
                process_count=metered,
            ),
            supports_background_jobs=False,
            supports_suspend=False,
            supports_snapshot=False,
            supports_reconnect=True,
            supports_secret_injection=False,
            supported_release_dispositions=frozenset(
                {
                    SandboxReleaseDisposition.DETACH,
                    SandboxReleaseDisposition.TERMINATE,
                }
            ),
            supports_terminal_purge=True,
            supports_automatic_terminal_retention=True,
            terminal_ttl_seconds=int(self._terminal_ttl.total_seconds()),
            max_retained_terminal_items=self._max_retained_terminal,
        )

    async def provision(self, spec, context, *, run_id):
        from sagents.v2.runtime.execution.sandbox.plugins._shared.admission import validate_resource_support
        from sagents.v2.runtime.execution.sandbox.plugins.local.support.resources import LocalResourceBoundary

        validate_resource_support(spec, await self.capabilities())
        if (
            spec.architecture != "native"
            or spec.filesystem_mode != FileSystemMode.WORKSPACE
        ):
            raise ValueError(
                "local sandbox requires native architecture and workspace filesystem mode"
            )
        if spec.process.allow_background_jobs:
            raise ValueError(
                "detached sandbox processes are not supported; use managed Shell jobs"
            )
        self._sweep_terminated()
        root_value = spec.metadata.get("host_workspace")
        if not isinstance(root_value, str):
            raise ValueError("local-workspace requires metadata.host_workspace")
        root = Path(root_value).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("host_workspace must be a directory")
        now = self._clock()
        ref = SandboxRef(
            sandbox_id=new_id("sandbox"),
            provider_id=self.provider_id,
            provider_version=self.provider_version,
            tenant_id=context.actor.tenant_id,
            owner_run_id=run_id,
            spec_hash=spec.spec_hash,
            policy_hash=spec.policy_hash,
        )
        row = _LocalRow(
            ref,
            spec,
            root,
            SandboxState.READY,
            now,
            now,
            accounting=workspace_accounting(root),
            process_slots=asyncio.Semaphore(spec.process.max_processes),
        )
        boundary_options = dict(self._boundary_options)
        environment = spec.metadata.get("tool_environment")
        if environment is not None:
            interpreter = environment["interpreter"]
            boundary_options.update(
                isolation_python=interpreter["executable"],
                extra_read_paths=tuple(environment["read_paths"]),
            )
        row.boundary = LocalResourceBoundary(row, **boundary_options)
        try:
            try:
                await row.boundary.prepare()
                if spec.network.mode == NetworkMode.PUBLIC_ONLY:
                    await row.boundary.verify_public_egress()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                if spec.network.mode != NetworkMode.PUBLIC_ONLY or isinstance(exc, SageV2Error):
                    raise
                raise SageV2Error(RuntimeErrorInfo(
                    code="sandbox.network_isolation_unavailable",
                    category=ErrorCategory.VALIDATION, safe_to_resume=False,
                    message=f"Cannot enforce public_only sandbox isolation: {exc}",
                )) from exc
        except BaseException:
            if row.boundary.network_broker is not None:
                await row.boundary.network_broker.close()
            row.boundary.remove()
            raise
        row.resource = row
        row.members[run_id] = row
        row.issued_runs.add(run_id)
        self._rows[ref.sandbox_id] = row
        return _LocalHandle(self, row)

    async def attach(self, ref, context):
        row = self._row(ref)
        from sagents.v2.runtime.execution.sandbox.plugins._shared.admission import validate_resource_support

        validate_resource_support(row.spec, await self.capabilities())
        self._require_ready(row)
        if row.ref.tenant_id != context.actor.tenant_id:
            raise PermissionError("tenant does not own sandbox")
        row.attached_clients += 1
        return _LocalHandle(self, row)

    async def share(self, ref, context, *, run_id, resume=False):
        """Lease this same sandbox to a child Run without broadening its policy.

        Called by trusted binding providers, never model-supplied IDs.
        Grants remain signed against the child owner and the same sandbox ID.
        """
        parent = self._row(ref)
        if parent.ref.tenant_id != context.actor.tenant_id:
            raise PermissionError("tenant does not own sandbox")
        resource = parent.resource
        async with resource.lease_lock:
            self._require_ready(parent)
            revision = 0
            if run_id in resource.issued_runs:
                previous = resource.members.get(run_id)
                if (not resume or previous is None
                        or not previous.lease_terminated or previous.attached_clients):
                    raise ValueError("sandbox already has a lease for this Run; attach its ref instead")
                # Replace a detached member, keeping its old handle fenced and
                # release revisions monotonic. Old release receipts stay valid
                # as idempotent observations and cannot close the new handle.
                revision = previous.revision + 1
            child = _LocalRow(
                ref=parent.ref.model_copy(update={"owner_run_id": run_id}),
                spec=parent.spec, root=parent.root, state=SandboxState.READY,
                created_at=self._clock(), updated_at=self._clock(), revision=revision,
                accounting=resource.accounting, process_slots=resource.process_slots,
            )
            child.boundary = resource.boundary
            child.resource = resource
            resource.members[run_id] = child
            resource.issued_runs.add(run_id)
            return _LocalHandle(self, child)

    async def share_run(self, parent_run_id, context, *, run_id, resume=False):
        """Acquire the declared descendant lease during standard resource binding."""
        candidates = [member for resource in self._rows.values()
                      for member in resource.members.values()
                      if member.ref.owner_run_id == parent_run_id and not member.lease_terminated
                      and member.ref.tenant_id == context.actor.tenant_id]
        if len(candidates) != 1:
            raise ValueError("parent Run must have exactly one live sandbox lease")
        return await self.share(candidates[0].ref, context, run_id=run_id, resume=resume)

    async def reacquire_workspace(self, ref, spec, context, *, run_id):
        """Rebuild lost local compute around the same durable host workspace.

        This does not replay a process or Tool. The execution checkpoint and
        individual Tool barriers still decide how unfinished work is recovered.
        """
        if (
            ref.provider_id != self.provider_id
            or ref.tenant_id != context.actor.tenant_id
            or ref.owner_run_id != run_id
            or ref.spec_hash != spec.spec_hash
            or ref.policy_hash != spec.policy_hash
        ):
            raise PermissionError("workspace reacquisition must preserve sandbox ownership and policy")
        if ref.sandbox_id in self._rows:
            return await self.attach(ref, context)
        return await self.provision(spec, context, run_id=run_id)

    async def inspect(self, ref):
        from .support.files import workspace_usage

        row = self._row(ref)
        state, revision = await self.inspect_state(ref)
        snapshot = SandboxSnapshot(
            ref=row.ref,
            state=state,
            revision=revision,
            created_at=row.created_at,
            updated_at=row.updated_at,
            attached_clients=row.attached_clients,
        )
        count, size = await bounded_to_thread("workspace-usage", partial(workspace_usage, row.root))
        return snapshot.model_copy(update={"file_count": count, "total_file_bytes": size})

    async def inspect_state(self, ref) -> tuple[SandboxState, int]:
        row = self._row(ref)
        state = SandboxState.TERMINATED if row.lease_terminated else row.resource.state
        return state, row.revision

    async def snapshot(self, ref) -> SandboxCheckpointRef:
        raise RuntimeError("local-workspace does not support snapshots")

    async def restore(self, checkpoint, context):
        raise RuntimeError("local-workspace does not support snapshots")

    async def release(self, request: SandboxReleaseRequest, context):
        row = self._row(request.ref)
        if row.ref.tenant_id != context.actor.tenant_id:
            raise PermissionError("tenant does not own sandbox")
        key = (request.ref.sandbox_id, request.ref.owner_run_id, request.idempotency_key)
        previous = self._release_receipts.get(key)
        if previous is not None:
            return previous.model_copy(update={"duplicate": True})
        if row.revision != request.expected_revision:
            raise RuntimeError("sandbox revision does not match release request")
        if request.disposition == SandboxReleaseDisposition.SNAPSHOT_AND_TERMINATE:
            raise RuntimeError("local-workspace does not support snapshot release")
        if request.disposition == SandboxReleaseDisposition.TERMINATE:
            await self.terminate(request.ref, TerminateMode.FORCE)
        receipt = SandboxReleaseReceipt(
            ref=request.ref,
            disposition=request.disposition,
            state=SandboxState.TERMINATED if row.lease_terminated else row.resource.state,
            compute_released=row.resource.state == SandboxState.TERMINATED,
            released_at=self._clock(),
        )
        self._release_receipts[key] = receipt
        return receipt

    async def terminate(self, ref, mode):
        del mode
        row = self._row(ref)
        resource = row.resource
        async with resource.lease_lock:
            if row.lease_terminated and (
                resource.state == SandboxState.TERMINATED
                or (any(not member.lease_terminated for member in resource.members.values())
                    and not row.active_tasks and not row.queued_tasks)
            ):
                return
            row.lease_terminated = True  # Fence this Run, including queued work.
            row.observed.clear()
            tasks = tuple(row.active_tasks | row.queued_tasks)
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            failures = [result for result in results if isinstance(result, Exception)]
            if not any(not member.lease_terminated for member in resource.members.values()):
                resource.terminating = True
                resource.state = SandboxState.LOST
                await resource.boundary.terminate()
                resource.state = SandboxState.TERMINATED
                resource.updated_at = self._clock()
            row.revision += 1
            row.updated_at = self._clock()
            self._sweep_terminated()
            if failures:
                raise RuntimeError("sandbox lease process cleanup failed") from failures[0]

    async def purge_terminated(self, ref) -> None:
        row = self._row(ref)
        if not row.lease_terminated or row.attached_clients != 0:
            raise RuntimeError("only detached terminated sandbox leases can be purged")
        resource = row.resource
        if row is not resource:
            resource.members.pop(ref.owner_run_id, None)
        if resource.state == SandboxState.TERMINATED and all(
            member.attached_clients == 0 for member in resource.members.values()
        ):
            self._purge_row(ref.sandbox_id)

    def _sweep_terminated(self) -> int:
        terminal = sorted(
            (
                row
                for row in self._rows.values()
                if row.state == SandboxState.TERMINATED
                and all(member.attached_clients == 0 for member in row.members.values())
            ),
            key=lambda row: (row.updated_at, row.ref.sandbox_id),
        )
        now = self._clock()
        purge_ids = {
            row.ref.sandbox_id
            for row in terminal
            if now - row.updated_at >= self._terminal_ttl
        }
        retained = [row for row in terminal if row.ref.sandbox_id not in purge_ids]
        while len(retained) > self._max_retained_terminal:
            purge_ids.add(retained.pop(0).ref.sandbox_id)
        for sandbox_id in purge_ids:
            self._purge_row(sandbox_id)
        return len(purge_ids)

    def _purge_row(self, sandbox_id: str) -> None:
        # Local workspace contents belong to the host. Retention removes only
        # kernel metadata and consumed grant nonces.
        row = self._rows.get(sandbox_id)
        if row is not None:
            row.boundary.remove()
        self._rows.pop(sandbox_id, None)
        self._used_nonces = {
            nonce: owner_sandbox_id
            for nonce, owner_sandbox_id in self._used_nonces.items()
            if owner_sandbox_id != sandbox_id
        }
        self._release_receipts = {
            key: value
            for key, value in self._release_receipts.items()
            if key[0] != sandbox_id
        }

    def _row(self, ref):
        row = self._rows.get(ref.sandbox_id)
        member = row.members.get(ref.owner_run_id) if row is not None else None
        if member is None or member.ref != ref:
            raise ValueError("sandbox reference is unknown")
        return member

    @staticmethod
    def _requested_path(row: _LocalRow, path: str) -> Path:
        """把 wire path / 宿主绝对路径 / 相对路径统一成未解析的宿主路径。"""

        from sagents.v2.runtime.execution.sandbox.plugins.local.support.paths import LocalSandboxPaths

        return LocalSandboxPaths(row.root, row.spec.workspace_root, sys.platform).host_path(path)

    def _path(self, row: _LocalRow, path: str) -> Path:
        candidate = Path(os.path.abspath(self._requested_path(row, path)))
        if candidate != row.root and row.root not in candidate.parents:
            raise PermissionError("path is outside the workspace")
        allowed = False
        for configured_root in row.spec.filesystem.allowed_roots:
            policy_relative = configured_root
            if policy_relative == row.spec.workspace_root:
                policy_relative = "."
            elif policy_relative.startswith(row.spec.workspace_root.rstrip("/") + "/"):
                policy_relative = policy_relative[
                    len(row.spec.workspace_root.rstrip("/")) + 1 :
                ]
            elif Path(policy_relative).is_absolute():
                continue
            policy_root = Path(os.path.abspath(row.root / policy_relative))
            if policy_root != row.root and row.root not in policy_root.parents:
                continue
            if candidate == policy_root or policy_root in candidate.parents:
                allowed = True
                break
        if not allowed:
            raise PermissionError("path is outside the allowed filesystem roots")
        # Native providers never follow workspace symlinks, even when requested.
        current = row.root
        for part in candidate.relative_to(row.root).parts:
            current = current / part
            if current.is_symlink():
                raise PermissionError("symlinks are not allowed")
        return candidate

    def _wire_path(self, row: _LocalRow, path: str) -> str:
        candidate = self._path(row, path)
        from sagents.v2.runtime.execution.sandbox.plugins.local.support.paths import LocalSandboxPaths

        return LocalSandboxPaths(row.root, row.spec.workspace_root, sys.platform).wire_path(candidate)

    def _authorize(self, row, operation, path, intent, grant):
        self._verify(row, operation.value, intent, grant)
        if intent.path != path:
            raise PermissionError("file path does not match the signed intent")
        if operation not in row.spec.filesystem.allowed_operations:
            raise PermissionError(f"file operation {operation.value!r} is not allowed")
        candidate = self._path(row, path)
        if operation in MUTATING_FILE_OPERATIONS:
            self._deny_protected(row, path, candidate)
        if (
            operation in {FileOperation.READ, FileOperation.LIST, FileOperation.DELETE}
            and not candidate.exists()
        ):
            raise FileNotFoundError(path)
        return candidate

    def _deny_protected(self, row: _LocalRow, path: str, candidate: Path) -> None:
        """写类操作命中 `protected_paths` 时拒绝。

        同时检查解析后的真实路径（symlink 指向受保护目录）和未解析的字面路径
        （受保护条目本身是指向工作区内其他目录的 symlink），两者任一命中即拒绝。
        """

        policy = row.spec.filesystem
        if not policy.protected_paths:
            return
        subjects = [candidate.relative_to(row.root).as_posix()]
        lexical = Path(os.path.normpath(self._requested_path(row, path)))
        try:
            subjects.append(lexical.relative_to(row.root).as_posix())
        except ValueError:
            # 字面路径落在工作区外（例如经宿主 symlink 进入）；解析后的路径
            # 已经在上面覆盖。
            pass
        for subject in subjects:
            entry = policy.protected_path_for(subject)
            if entry is not None:
                raise SageV2Error(
                    RuntimeErrorInfo(
                        code="sandbox.protected_path",
                        category=ErrorCategory.POLICY_DENIED,
                        message=(
                            f"path {path!r} is protected by sandbox policy ({entry})"
                        ),
                        safe_to_resume=True,
                        # 拒绝发生在任何写入之前：让执行器按"干净失败"处理，
                        # 不进入 outcome-unknown 的人工核对流程。
                        metadata={
                            "protected_path": entry,
                            "side_effect_state": "not_applied",
                        },
                    )
                )

    async def _recover_process(self, row: _LocalRow) -> None:
        if row.lease_terminated:
            return
        row = row.resource
        if row.state != SandboxState.LOST or row.failure is None or row.terminating:
            return
        async with row.recovery_lock:
            if (row.state != SandboxState.LOST or row.terminating
                    or any(member.active_tasks for member in row.members.values())):
                return
            if row.recovery_attempts >= 1:
                return
            # Cleanup can reduce workspace usage before the next process starts.
            # Do not consume the one recovery attempt while still over quota.
            failure = row.failure
            try:
                used = await row.boundary.measure_disk_bytes()
                if used > row.spec.resources.disk_mb * 1024**2:
                    return
                row.recovery_attempts += 1
                await bounded_to_thread("workspace-usage", row.boundary.check_recovery)
            except Exception as exc:
                row.failure = row.failure.model_copy(update={
                    "message": f"{row.failure.message}; recovery probe failed: {type(exc).__name__}: {exc}",
                    "metadata": {**row.failure.metadata,
                                 "recovery_error": f"{type(exc).__name__}: {exc}"},
                })
                return
            # Only future operations are admitted. Never replay the interrupted
            # command, which may already have changed the durable workspace.
            if row.terminating or row.state != SandboxState.LOST or row.failure is not failure:
                return
            row.failure = None
            row.state = SandboxState.READY
            row.updated_at = self._clock()

    @staticmethod
    def _require_ready(row: _LocalRow, *, operation: str | None = None) -> None:
        if row.lease_terminated:
            raise SageV2Error(RuntimeErrorInfo(
                code="sandbox.lease_released", category=ErrorCategory.RESOURCE_LOST,
                message=f"sandbox lease for Run {row.ref.owner_run_id} has been released; other members are unaffected",
                metadata={"side_effect_state": "not_applied", "sandbox_id": row.ref.sandbox_id},
            ))
        row = row.resource
        if row.state == SandboxState.READY and not row.terminating:
            return
        workspace_available = row.root.is_dir()
        # File I/O has its own signed policy and descriptor containment. Losing
        # supervised processes does not invalidate that independent capability.
        if (row.state == SandboxState.LOST and not row.terminating and row.failure is not None
                and workspace_available and operation in {op.value for op in FileOperation}):
            return
        resumable = row.state == SandboxState.LOST and not row.terminating and workspace_available
        failure = row.failure or RuntimeErrorInfo(
            code="sandbox.lost",
            category=ErrorCategory.RESOURCE_LOST,
            message=f"sandbox state={row.state.value}; no original failure was recorded",
        )
        raise SageV2Error(failure.model_copy(update={
            "safe_to_resume": resumable,
            "retryable": False,
            "message": (
                f"{failure.message}; state={row.state.value}; "
                f"workspace={row.root}; workspace_available={workspace_available}; "
                f"recovery_attempts={row.recovery_attempts}/1; "
                + ("process execution is blocked; file tools remain available for inspection and cleanup"
                   if resumable and row.failure is not None
                   else "host must restore the execution environment")
            ),
            "metadata": {**failure.metadata, "sandbox_id": row.ref.sandbox_id,
                         "state": row.state.value, "workspace_available": workspace_available,
                         "available_capabilities": ["filesystem"] if resumable and row.failure is not None else [],
                         "recovery_attempts": row.recovery_attempts,
                         "side_effect_state": "not_applied"},
        }))

    def _verify(self, row, operation, intent, grant, *, check_ready=True):
        signature = hmac.new(
            self.verification_key, grant_payload(grant), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, grant.signature):
            raise PermissionError("sandbox grant signature is invalid")
        if grant.expires_at <= self._clock() or grant.nonce in self._used_nonces:
            raise PermissionError("sandbox grant is expired or already used")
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
        ):
            raise PermissionError("sandbox grant does not match the operation")
        if operation not in grant.allowed_operations:
            raise PermissionError("sandbox grant does not allow this operation")
        if check_ready:
            self._require_ready(row, operation=operation)
        if grant.single_use:
            self._used_nonces[grant.nonce] = row.ref.sandbox_id

    @staticmethod
    def _stat(row: _LocalRow, candidate: Path, *, hash_content: bool = True) -> FileStat:
        from .support import files
        from .support.paths import LocalSandboxPaths

        wire_path = LocalSandboxPaths(row.root, row.spec.workspace_root, sys.platform).wire_path(candidate)
        info = candidate.stat(follow_symlinks=False)
        is_file = stat.S_ISREG(info.st_mode)
        content_hash = None
        if is_file and hash_content:
            content = files.read(
                row.root, candidate.relative_to(row.root),
                row.spec.filesystem.max_file_bytes or row.spec.resources.memory_mb * 1024**2,
            )
            content_hash = f"sha256:{hashlib.sha256(content).hexdigest()}"
        return FileStat(
            path=wire_path,
            size=info.st_size if is_file else 0,
            is_file=is_file,
            is_directory=stat.S_ISDIR(info.st_mode),
            content_hash=content_hash,
        )
