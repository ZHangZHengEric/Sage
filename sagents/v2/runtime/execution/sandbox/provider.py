"""Enforcement ports for v2 filesystem, process, network, and sandbox lifecycle.

Policy decides whether an operation is allowed; an Interaction may obtain human
approval; these Provider interfaces are still responsible for enforcing the
exact signed intent at the resource boundary.
"""

from __future__ import annotations

from typing import Protocol, AsyncContextManager

from sagents.v2.runtime.execution.sandbox.contracts import (
    FileOperation,
    FileScanEntry,
    FileStat,
    NetworkRequest,
    NetworkResult,
    OperationIntent,
    ProcessRequest,
    ProcessResult,
    ResolvedSandboxSpec,
    SandboxCapabilities,
    SandboxCheckpointRef,
    SandboxGrant,
    SandboxRef,
    SandboxReleaseReceipt,
    SandboxReleaseRequest,
    SandboxSnapshot,
    TerminateMode,
)
from sagents.v2.contracts.principals import RequestContext


class SandboxFileSystem(Protocol):
    def normalize_path(self, path: str) -> str:
        """Resolve a caller path into this sandbox's canonical namespace."""
        ...

    async def read_bytes(
        self, path: str, *, intent: OperationIntent, grant: SandboxGrant
    ) -> bytes: ...

    async def write_bytes(
        self,
        path: str,
        content: bytes,
        *,
        intent: OperationIntent,
        grant: SandboxGrant,
        overwrite: bool = True,
    ) -> FileStat: ...

    async def delete(
        self, path: str, *, intent: OperationIntent, grant: SandboxGrant
    ) -> None:
        """Delete one file or an empty directory; never recursively remove data."""
        ...

    async def stat(
        self, path: str, *, intent: OperationIntent, grant: SandboxGrant
    ) -> FileStat: ...

    async def list_paths(
        self, path: str, *, intent: OperationIntent, grant: SandboxGrant
    ) -> tuple[FileStat, ...]:
        """List directory metadata. Content hashes are optional."""
        ...


class SandboxFileScanner(Protocol):
    """Optional bounded metadata scan; existing filesystems need not implement it."""

    async def scan_paths(
        self, path: str, *, intent: OperationIntent, grant: SandboxGrant,
        max_entries: int, excluded_dirs: tuple[str, ...],
    ) -> tuple[FileScanEntry, ...]:
        """Bounded metadata-only file scan; skip hidden entries and excluded trees.

        Versions are opaque change tokens, not content hashes. No symlinks or
        hard links are followed. Exceeding the entry budget raises OverflowError.
        """
        ...


class SandboxIndexAccess(SandboxFileScanner, Protocol):
    """Signed access to a cached document. Neither check may read a body."""

    def authorize_index(
        self, path: str, operation: FileOperation, *, intent: OperationIntent,
        grant: SandboxGrant, size: int = 0, version: str | None = None,
    ) -> bool: ...

    async def index_entry(
        self, path: str, *, intent: OperationIntent, grant: SandboxGrant,
    ) -> FileScanEntry: ...


class SandboxProcessStream(Protocol):
    async def write_stdin(self, data: bytes) -> None: ...
    async def close_stdin(self) -> None: ...
    async def read_stdout(self, max_bytes: int = 65536) -> bytes: ...
    async def read_stderr(self, max_bytes: int = 65536) -> bytes: ...
    async def wait(self) -> int: ...


class SandboxProcessRuntime(Protocol):
    def open_process(
        self, request: ProcessRequest, *, intent: OperationIntent, grant: SandboxGrant
    ) -> AsyncContextManager[SandboxProcessStream]: ...

    async def run(
        self,
        request: ProcessRequest,
        *,
        intent: OperationIntent,
        grant: SandboxGrant,
    ) -> ProcessResult: ...


class SandboxNetworkRuntime(Protocol):
    async def request(
        self,
        request: NetworkRequest,
        *,
        intent: OperationIntent,
        grant: SandboxGrant,
    ) -> NetworkResult: ...


class SandboxHandle(Protocol):
    """Run-scoped access to one provisioned or reattached sandbox.

    Providers may expose ``describe_environment() -> dict`` (sync or async) to
    publish their actual OS, directories, environment variables and path rules.
    Composition projects it into Agent context without interpreting mappings.
    Providers supporting Team sharing expose ``share(*, run_id, context)`` on
    the handle: it returns a Run-owned lease with the same sandbox_id and policy,
    independent revocation, and resource accounting shared by all live members.
    """

    @property
    def ref(self) -> SandboxRef: ...
    @property
    def workspace_identity(self) -> str: ...
    # Equal for handles sharing backing files, even with different Run IDs or
    # virtual path aliases. Providers must include their storage namespace.
    @property
    def filesystem(self) -> SandboxFileSystem: ...
    @property
    def process(self) -> SandboxProcessRuntime: ...
    @property
    def network(self) -> SandboxNetworkRuntime: ...

    async def status(self) -> SandboxSnapshot: ...
    async def suspend(self) -> SandboxCheckpointRef: ...
    async def close(self) -> None: ...
    async def destroy(self) -> None: ...


class SandboxProvider(Protocol):
    """Provision and recover sandboxes with honestly reported capabilities."""

    async def capabilities(self) -> SandboxCapabilities: ...

    async def provision(
        self, spec: ResolvedSandboxSpec, context: RequestContext, *, run_id: str
    ) -> SandboxHandle: ...

    async def attach(
        self, ref: SandboxRef, context: RequestContext
    ) -> SandboxHandle: ...

    async def inspect(self, ref: SandboxRef) -> SandboxSnapshot: ...

    async def snapshot(self, ref: SandboxRef) -> SandboxCheckpointRef: ...

    async def restore(
        self, checkpoint: SandboxCheckpointRef, context: RequestContext
    ) -> SandboxHandle: ...

    async def release(
        self, request: SandboxReleaseRequest, context: RequestContext
    ) -> SandboxReleaseReceipt: ...

    async def terminate(self, ref: SandboxRef, mode: TerminateMode) -> None: ...

    async def purge_terminated(self, ref: SandboxRef) -> None: ...
