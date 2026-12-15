from __future__ import annotations

from sagents.v2.runtime.execution.sandbox import ResourceLimits

import asyncio
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.runtime.execution.sandbox import (
    FileOperation,
    FileSystemPolicy,
    LifecyclePolicy,
    LocalWorkspaceSandboxProvider,
    NetworkMode,
    NetworkPolicy,
    NetworkRequest,
    NetworkResult,
    OperationIntent,
    ProcessPolicy,
    ProcessRequest,
    ResolvedSandboxSpec,
    SandboxDurability,
    SandboxGrantIssuer,
    SandboxReleaseDisposition,
    SandboxReleaseRequest,
    SandboxState,
)


# GitHub-hosted Ubuntu denies the user namespace bubblewrap needs, and its
# Python lives outside the system directories the sandbox mounts. These checks
# still run on a host that allows user namespaces.
_SKIP_SANDBOX_PROCESS_IN_CI = pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true",
    reason="CI does not run Linux sandbox process checks",
)

CONTEXT = RequestContext(
    actor=ActorRef(principal_id="user_1", principal_type=PrincipalType.USER)
)


async def provision(
    root: Path,
    *,
    max_total_bytes: int = 2048,
    max_file_bytes: int = 1024,
    allowed_roots: tuple[str, ...] = ("/workspace",),
    process_read_only: bool = False,
    process_enabled: bool = True,
    allowed_executables: tuple[str, ...] = ("python",),
    protected_paths: tuple[str, ...] = (),
    allow_symlinks: bool = False,
    max_output_bytes: int = 32,
    max_wall_time_seconds: float = 2,
    network: NetworkPolicy | None = None,
    read_paths: tuple[str, ...] = (),
):
    issuer = SandboxGrantIssuer(b"local-provider-test-key-32-bytes!!")
    # Match command lookup to the Python environment allowed below; the host
    # PATH may resolve "python" to a different installation.
    provider = LocalWorkspaceSandboxProvider(
        issuer.verification_key,
        command_path=os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        read_paths=(*read_paths, sys.prefix),
    )
    handle = await provider.provision(
        ResolvedSandboxSpec(
            resources=ResourceLimits(require_hard_limits=False),
            spec_hash="sha256:spec",
            architecture="native",
            network=network or NetworkPolicy(),
            filesystem=FileSystemPolicy(
                allowed_operations=frozenset(FileOperation),
                allowed_roots=allowed_roots,
                protected_paths=protected_paths,
                max_file_bytes=max_file_bytes,
                max_total_bytes=max_total_bytes,
                allow_symlinks=allow_symlinks,
            ),
            process=ProcessPolicy(
                enabled=process_enabled,
                read_only=process_read_only,
                allowed_executables=allowed_executables,
                allow_shell=True,
                max_wall_time_seconds=max_wall_time_seconds,
                max_output_bytes=max_output_bytes,
            ),
            policy_hash="sha256:policy",
            metadata={"host_workspace": str(root)},
        ),
        CONTEXT,
        run_id="run_1",
    )
    return issuer, handle


def authorization(issuer, handle, operation, **fields):
    if operation == "process.run":
        request = ProcessRequest(argv=fields["argv"], cwd=fields["path"])
        fields.setdefault("metadata", {"process_request_digest": request.digest()})
    intent = OperationIntent(
        operation=operation,
        run_id="run_1",
        tool_call_id="call_1",
        sandbox_id=handle.ref.sandbox_id,
        **fields,
    )
    grant = issuer.issue(
        ref=handle.ref,
        intent=intent,
        allowed_operations=frozenset({operation}),
    )
    return intent, grant


@pytest.mark.asyncio
async def test_protected_paths_guard_file_api_and_refuse_writable_processes(tmp_path):
    issuer, handle = await provision(
        tmp_path, protected_paths=(".git/config",), allowed_executables=("sh",)
    )
    caps = await handle.provider.capabilities()
    assert caps.isolation_level.value == "process"
    (tmp_path / ".git").mkdir()
    target = tmp_path / ".git/config"
    target.write_text("original")
    intent, grant = authorization(issuer, handle, "write", path=".git/config")
    with pytest.raises(SageV2Error) as denied:
        await handle.filesystem.write_bytes(
            ".git/config", b"changed", intent=intent, grant=grant
        )
    assert denied.value.info.code == "sandbox.protected_path"
    assert target.read_text() == "original"
    # A process grant cannot override a protected-path policy.
    argv = ("sh", "-c", "printf process > .git/config")
    intent, grant = authorization(
        issuer, handle, "process.run", executable="sh", argv=argv, path="/workspace"
    )
    with pytest.raises(PermissionError, match="protected_paths"):
        await handle.process.run(
            ProcessRequest(argv=argv, cwd="/workspace"), intent=intent, grant=grant
        )
    assert target.read_text() == "original"
    await handle.destroy()


@pytest.mark.asyncio
async def test_local_workspace_reads_and_writes_only_with_matching_signed_grants(
    tmp_path: Path,
):
    issuer, handle = await provision(tmp_path)
    intent, grant = authorization(issuer, handle, "create", path="note.txt")
    stat = await handle.filesystem.write_bytes(
        "note.txt", b"hello", intent=intent, grant=grant, overwrite=False
    )
    read_intent, read_grant = authorization(
        issuer, handle, "read", path="/workspace/note.txt"
    )

    assert stat.path == ("/workspace/note.txt" if sys.platform == "linux" else str(tmp_path / "note.txt"))
    assert (
        await handle.filesystem.read_bytes(
            "/workspace/note.txt", intent=read_intent, grant=read_grant
        )
        == b"hello"
    )
    assert (tmp_path / "note.txt").read_bytes() == b"hello"


@pytest.mark.asyncio
async def test_local_workspace_retention_removes_only_kernel_metadata(tmp_path: Path):
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)

    def clock():
        return now

    issuer = SandboxGrantIssuer(b"local-provider-test-key-32-bytes!!", clock=clock)
    provider = LocalWorkspaceSandboxProvider(
        issuer.verification_key,
        clock=clock,
        terminal_ttl_seconds=10,
        max_retained_terminal_items=1,
    )
    resolved = ResolvedSandboxSpec(
        resources=ResourceLimits(require_hard_limits=False),
        spec_hash="sha256:retention",
        architecture="native",
        filesystem=FileSystemPolicy(
            allowed_operations=frozenset(FileOperation),
            max_file_bytes=1024,
            max_total_bytes=2048,
        ),
        process=ProcessPolicy(enabled=False),
        policy_hash="sha256:retention-policy",
        metadata={"host_workspace": str(tmp_path)},
    )
    handle = await provider.provision(resolved, CONTEXT, run_id="run-retention")
    host_file = tmp_path / "host-owned.txt"
    host_file.write_text("keep", encoding="utf-8")
    await handle.destroy()
    now += timedelta(seconds=11)
    await provider.provision(resolved, CONTEXT, run_id="run-trigger")

    with pytest.raises(ValueError, match="unknown"):
        await provider.inspect(handle.ref)
    assert host_file.read_text(encoding="utf-8") == "keep"
    caps = await provider.capabilities()
    assert caps.supports_automatic_terminal_retention is True


@pytest.mark.asyncio
async def test_active_workspace_release_reprovisions_without_losing_host_files(
    tmp_path: Path,
):
    issuer = SandboxGrantIssuer(b"local-provider-test-key-32-bytes!!")
    provider = LocalWorkspaceSandboxProvider(issuer.verification_key)
    resolved = ResolvedSandboxSpec(
        resources=ResourceLimits(require_hard_limits=False),
        spec_hash="sha256:active-workspace",
        architecture="native",
        filesystem=FileSystemPolicy(
            allowed_operations=frozenset(FileOperation),
        ),
        lifecycle=LifecyclePolicy(
            durability=SandboxDurability.DURABLE_EXTERNAL,
            safe_pause_behavior=SandboxReleaseDisposition.TERMINATE,
        ),
        policy_hash="sha256:active-workspace-policy",
        metadata={"host_workspace": str(tmp_path)},
    )
    handle = await provider.provision(resolved, CONTEXT, run_id="run_1")
    (tmp_path / "durable.txt").write_text("kept", encoding="utf-8")
    status = await handle.status()

    receipt = await provider.release(
        SandboxReleaseRequest(
            ref=handle.ref,
            disposition=SandboxReleaseDisposition.TERMINATE,
            reason="approval_required",
            expected_revision=status.revision,
            idempotency_key="release-active-workspace",
        ),
        CONTEXT,
    )
    recreated = await provider.provision(resolved, CONTEXT, run_id="run_1")

    assert receipt.compute_released is True
    assert receipt.state == SandboxState.TERMINATED
    assert recreated.ref.sandbox_id != handle.ref.sandbox_id
    assert (tmp_path / "durable.txt").read_text(encoding="utf-8") == "kept"


@pytest.mark.asyncio
async def test_local_workspace_maps_host_paths_at_the_sandbox_boundary(
    tmp_path: Path,
):
    _, handle = await provision(tmp_path)
    inside = tmp_path / "nested" / "note.txt"
    assert handle.filesystem.normalize_path(str(inside)) == (
        "/workspace/nested/note.txt" if sys.platform == "linux" else str(inside)
    )
    with pytest.raises(PermissionError, match="outside"):
        handle.filesystem.normalize_path(str(tmp_path.parent / "outside.txt"))


@pytest.mark.asyncio
async def test_local_workspace_denies_traversal_and_grant_replay(tmp_path: Path):
    issuer, handle = await provision(tmp_path)
    intent, grant = authorization(issuer, handle, "create", path="../escape.txt")
    with pytest.raises(PermissionError, match="outside"):
        await handle.filesystem.write_bytes(
            "../escape.txt", b"bad", intent=intent, grant=grant
        )

    valid_intent, valid_grant = authorization(
        issuer, handle, "create", path="inside.txt"
    )
    await handle.filesystem.write_bytes(
        "inside.txt", b"ok", intent=valid_intent, grant=valid_grant
    )
    with pytest.raises(PermissionError, match="already used"):
        await handle.filesystem.write_bytes(
            "inside.txt", b"again", intent=valid_intent, grant=valid_grant
        )


@pytest.mark.asyncio
async def test_local_workspace_binds_file_grant_to_the_requested_path(tmp_path: Path):
    issuer, handle = await provision(tmp_path)
    intent, grant = authorization(issuer, handle, "create", path="allowed.txt")

    with pytest.raises(PermissionError, match="signed intent"):
        await handle.filesystem.write_bytes(
            "different.txt", b"blocked", intent=intent, grant=grant
        )

    assert not (tmp_path / "different.txt").exists()


@pytest.mark.asyncio
async def test_local_workspace_enforces_total_workspace_bytes(tmp_path: Path):
    issuer, handle = await provision(tmp_path, max_total_bytes=6)
    first_intent, first_grant = authorization(
        issuer, handle, "create", path="first.txt"
    )
    await handle.filesystem.write_bytes(
        "first.txt", b"1234", intent=first_intent, grant=first_grant
    )
    second_intent, second_grant = authorization(
        issuer, handle, "create", path="second.txt"
    )

    with pytest.raises(ValueError, match="max_total_bytes"):
        await handle.filesystem.write_bytes(
            "second.txt", b"789", intent=second_intent, grant=second_grant
        )


@pytest.mark.asyncio
async def test_local_workspace_enforces_configured_subdirectory_roots(tmp_path: Path):
    (tmp_path / "allowed").mkdir()
    issuer, handle = await provision(
        tmp_path, allowed_roots=("/workspace/allowed",), process_enabled=False
    )
    intent, grant = authorization(issuer, handle, "create", path="outside.txt")

    with pytest.raises(PermissionError, match="allowed filesystem roots"):
        await handle.filesystem.write_bytes(
            "outside.txt", b"blocked", intent=intent, grant=grant
        )


@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_local_process_is_argv_only_allowlisted_and_output_bounded(
    tmp_path: Path,
):
    issuer, handle = await provision(tmp_path)
    request = ProcessRequest(
        argv=("python", "-c", "print('x' * 100)"), cwd="/workspace"
    )
    intent, grant = authorization(
        issuer,
        handle,
        "process.run",
        path=request.cwd,
        executable="python",
        argv=request.argv,
    )

    result = await handle.process.run(request, intent=intent, grant=grant)

    assert result.exit_code == 0
    assert result.truncated is True
    assert len(result.stdout) <= 32


@pytest.mark.asyncio
@pytest.mark.timeout(8)
@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_local_process_cancellation_reaps_descendants_and_releases_slot(
    tmp_path: Path,
):
    issuer, handle = await provision(tmp_path, allowed_executables=("bash",))
    running_request = ProcessRequest(
        argv=(
            "bash",
            "-c",
            "trap '' TERM; (sleep 3; touch leaked-after-kill.txt) & wait",
        ),
        cwd="/workspace",
    )
    running_intent, running_grant = authorization(
        issuer,
        handle,
        "process.run",
        path=running_request.cwd,
        executable="bash",
        argv=running_request.argv,
    )
    running = asyncio.create_task(
        handle.process.run(running_request, intent=running_intent, grant=running_grant)
    )
    await asyncio.sleep(0.2)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, timeout=4)

    echo_request = ProcessRequest(argv=("bash", "-c", "echo alive"), cwd="/workspace")
    echo_intent, echo_grant = authorization(
        issuer,
        handle,
        "process.run",
        path=echo_request.cwd,
        executable="bash",
        argv=echo_request.argv,
    )
    echoed = await asyncio.wait_for(
        handle.process.run(echo_request, intent=echo_intent, grant=echo_grant),
        timeout=2,
    )
    assert echoed.stdout.strip() == b"alive"

    # The child would create this file after its direct parent was killed if
    # cancellation failed to terminate the complete process group.
    await asyncio.sleep(1.1)
    assert not (tmp_path / "leaked-after-kill.txt").exists()


@pytest.mark.asyncio
async def test_local_process_denies_unlisted_executable(tmp_path: Path):
    issuer, handle = await provision(tmp_path)
    request = ProcessRequest(argv=("sh", "-c", "echo unsafe"), cwd="/workspace")
    intent, grant = authorization(
        issuer,
        handle,
        "process.run",
        path=request.cwd,
        executable="sh",
        argv=request.argv,
    )
    with pytest.raises(PermissionError, match="not allowed"):
        await handle.process.run(request, intent=intent, grant=grant)


READ_ONLY_EXECUTABLES = ("cat", "head", "wc", "ls", "grep", "find", "git")


async def run_read_only(tmp_path: Path, argv: tuple[str, ...], **provision_kwargs):
    issuer, handle = await provision(
        tmp_path,
        process_read_only=True,
        allowed_executables=provision_kwargs.pop(
            "allowed_executables", READ_ONLY_EXECUTABLES
        ),
        **provision_kwargs,
    )
    request = ProcessRequest(argv=argv, cwd="/workspace")
    intent, grant = authorization(
        issuer,
        handle,
        "process.run",
        path=request.cwd,
        executable=argv[0],
        argv=argv,
    )
    return await handle.process.run(request, intent=intent, grant=grant)


@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_read_only_process_accepts_official_pipefail_wrapper(tmp_path):
    (tmp_path / "note.txt").write_text("needle\n")
    result = await run_read_only(
        tmp_path, ("bash", "-o", "pipefail", "-c", "cat note.txt | head -n 1")
    )
    assert result.exit_code == 0
    assert result.stdout == b"needle\n"
    failed = await run_read_only(
        tmp_path, ("bash", "-o", "pipefail", "-c", "cat missing.txt | head -n 1")
    )
    assert failed.exit_code != 0
    assert b"missing.txt" in failed.stderr


@pytest.mark.asyncio
async def test_read_only_pipefail_wrapper_keeps_grammar_restrictions(tmp_path):
    with pytest.raises(PermissionError, match="read-only"):
        await run_read_only(
            tmp_path, ("bash", "-o", "pipefail", "-c", "cat note.txt > out.txt")
        )
    assert not (tmp_path / "out.txt").exists()


@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_read_only_process_runs_validated_pipelines_inside_os_sandbox(
    tmp_path: Path,
):
    """只读模式接受 read_only_shell 语法的管道，在系统只读沙箱中执行。"""

    (tmp_path / "note.txt").write_text("needle\nhay\n", encoding="utf-8")

    result = await run_read_only(tmp_path, ("bash", "-c", "cat note.txt | head -n 1"))
    assert (result.exit_code, result.stdout, result.stderr) == (0, b"needle\n", b"")
    assert result.argv == ("bash", "-c", "cat note.txt | head -n 1")

    counted = await run_read_only(tmp_path, ("sh", "-c", "cat note.txt | wc -l"))
    assert counted.exit_code == 0
    assert counted.stdout.strip() == b"2"

    # 管道最后一段的退出码就是结果；各段的 stderr 汇总到一起。
    failed = await run_read_only(
        tmp_path, ("bash", "-c", "cat missing.txt | head -n 1")
    )
    assert failed.exit_code == 0
    assert failed.stdout == b""
    assert b"missing.txt" in failed.stderr
    single = await run_read_only(tmp_path, ("bash", "-c", "cat missing.txt"))
    assert single.exit_code != 0
    assert b"missing.txt" in single.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argv, message",
    (
        (("python", "-c", "print(1)"), "accepts only a validated shell command"),
        (("bash", "-lc", "ls"), "accepts only a validated shell command"),
        (("bash", "-c", "./cat note.txt"), "without a path"),
        (("bash", "-c", "/bin/cat note.txt"), "without a path"),
        (("bash", "-c", "cat note.txt > out.txt"), "read-only"),
        (("bash", "-c", "cat $(pwd)/note.txt"), "read-only"),
        (("bash", "-c", "cat ../secret.txt"), "inside the workspace"),
    ),
)
async def test_read_only_process_rejects_everything_outside_the_grammar(
    tmp_path: Path, argv: tuple[str, ...], message: str
):
    (tmp_path / "note.txt").write_text("needle\n", encoding="utf-8")

    with pytest.raises(PermissionError, match=message):
        await run_read_only(tmp_path, argv)

    assert not (tmp_path / "out.txt").exists()


@pytest.mark.asyncio
async def test_read_only_process_honours_the_executable_allowlist(tmp_path: Path):
    (tmp_path / "note.txt").write_text("needle\n", encoding="utf-8")

    with pytest.raises(PermissionError, match="not allowed"):
        await run_read_only(
            tmp_path, ("bash", "-c", "cat note.txt"), allowed_executables=("ls",)
        )


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
@pytest.mark.timeout(30)
async def test_read_only_git_ignores_repository_hooks_and_helpers(tmp_path: Path):
    """仓库配置里的 fsmonitor / external diff / hooks 都不会被只读 git 执行。"""

    def git(*args: str) -> None:
        subprocess.run(
            ("git", *args),
            cwd=tmp_path,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    marker = tmp_path / "marker"
    helper = tmp_path / "helper.sh"
    helper.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n", encoding="utf-8")
    helper.chmod(0o755)
    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "test")
    git("config", "core.fsmonitor", str(helper))
    git("config", "diff.external", str(helper))
    git("config", "core.hooksPath", str(tmp_path / "hooks"))
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "post-index-change").write_text(
        f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8"
    )
    (tmp_path / "hooks" / "post-index-change").chmod(0o755)
    (tmp_path / "tracked.txt").write_text("one\n", encoding="utf-8")
    git(
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "add",
        "tracked.txt",
    )
    git(
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-q",
        "-m",
        "one",
    )
    (tmp_path / "tracked.txt").write_text("two\n", encoding="utf-8")
    marker.unlink(missing_ok=True)

    # Apple's git shim may initialize Xcode before reaching git. This test
    # checks repository helper isolation, not toolchain cold-start latency.
    status = await run_read_only(
        tmp_path,
        ("bash", "-c", "git status --short"),
        max_output_bytes=4096,
        max_wall_time_seconds=8,
    )
    diff = await run_read_only(
        tmp_path,
        ("bash", "-c", "git diff"),
        max_output_bytes=4096,
        max_wall_time_seconds=8,
    )
    log = await run_read_only(
        tmp_path,
        ("bash", "-c", "git log --oneline | head -n 1"),
        max_output_bytes=4096,
        max_wall_time_seconds=8,
    )

    assert status.exit_code == 0
    assert b"tracked.txt" in status.stdout
    assert diff.exit_code == 0
    assert b"-one" in diff.stdout and b"+two" in diff.stdout
    assert log.exit_code == 0 and b"one" in log.stdout
    assert not marker.exists(), "a repository-configured helper was executed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    (
        "touch changed.txt",
        "echo changed > note.txt",
        'python -c \'open("changed.txt", "w").write("x")\'',
        "find . -delete",
        "git diff --output=changed.patch",
    ),
)
async def test_read_only_process_rejects_mutating_shell_commands(
    tmp_path: Path, command: str
):
    (tmp_path / "note.txt").write_text("needle\n", encoding="utf-8")

    with pytest.raises(PermissionError, match="read-only"):
        await run_read_only(tmp_path, ("bash", "-c", command))

    assert not (tmp_path / "changed.txt").exists()
    assert not (tmp_path / "changed.patch").exists()
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "needle\n"


@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_local_process_binds_grant_to_argv_and_does_not_inherit_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SAGE_TEST_HOST_SECRET", "must-not-leak")
    issuer, handle = await provision(tmp_path)
    approved = ProcessRequest(
        argv=("python", "-c", "print('approved')"), cwd="/workspace"
    )
    intent, grant = authorization(
        issuer,
        handle,
        "process.run",
        path=approved.cwd,
        executable=approved.argv[0],
        argv=approved.argv,
    )
    changed = ProcessRequest(
        argv=(
            "python",
            "-c",
            "import os; print(os.environ.get('SAGE_TEST_HOST_SECRET', 'absent'))",
        ),
        cwd="/workspace",
    )

    with pytest.raises(PermissionError, match="signed intent"):
        await handle.process.run(changed, intent=intent, grant=grant)

    clean_intent, clean_grant = authorization(
        issuer,
        handle,
        "process.run",
        path=changed.cwd,
        executable=changed.argv[0],
        argv=changed.argv,
    )
    result = await handle.process.run(changed, intent=clean_intent, grant=clean_grant)
    assert result.stdout.strip() == b"absent"


# ---------- FileSystemPolicy.protected_paths（本地 provider） ----------


def _seed_git_dir(root: Path) -> tuple[Path, Path]:
    hooks = root / ".git" / "hooks"
    hooks.mkdir(parents=True)
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\n", encoding="utf-8")
    config = root / ".git" / "config"
    config.write_text("[core]\n", encoding="utf-8")
    return hook, config


@pytest.mark.asyncio
async def test_local_workspace_denies_every_mutating_spelling_of_protected_paths(
    tmp_path: Path,
):
    hook, config = _seed_git_dir(tmp_path)
    issuer, handle = await provision(
        tmp_path, protected_paths=(".git/hooks", ".git/config")
    )

    attempts = (
        ("create", ".git/hooks/post-commit"),
        ("write", ".git/hooks/pre-commit"),
        ("write", "/workspace/.git/config"),
        ("write", str(config)),  # 宿主绝对路径写法
        ("create", ".GIT/HOOKS/post-commit"),  # 大小写变体
        ("create", "src/../.git/hooks/post-commit"),
        ("create", ".git//hooks//post-commit"),
        ("create", ".git/config:stream"),  # Windows ADS 写法
        ("create", ".git/hooks/nested/deeper"),
    )
    for operation, path in attempts:
        intent, grant = authorization(issuer, handle, operation, path=path)
        with pytest.raises(SageV2Error) as denied:
            await handle.filesystem.write_bytes(
                path, b"evil", intent=intent, grant=grant
            )
        assert denied.value.info.code == "sandbox.protected_path", path
        assert denied.value.info.category == ErrorCategory.POLICY_DENIED
        assert denied.value.info.safe_to_resume is True
        assert denied.value.info.metadata["side_effect_state"] == "not_applied"
        assert denied.value.info.metadata["protected_path"] in {
            ".git/hooks",
            ".git/config",
        }
    delete_intent, delete_grant = authorization(
        issuer, handle, "delete", path=".git/hooks/pre-commit"
    )
    with pytest.raises(SageV2Error) as denied:
        await handle.filesystem.delete(
            ".git/hooks/pre-commit", intent=delete_intent, grant=delete_grant
        )
    assert denied.value.info.code == "sandbox.protected_path"

    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\n"
    assert config.read_text(encoding="utf-8") == "[core]\n"
    assert sorted(value.name for value in (tmp_path / ".git").iterdir()) == [
        "config",
        "hooks",
    ]
    assert [value.name for value in (tmp_path / ".git" / "hooks").iterdir()] == [
        "pre-commit"
    ]
    assert not (tmp_path / ".GIT").exists() or (tmp_path / ".GIT").samefile(
        tmp_path / ".git"
    )


@pytest.mark.asyncio
async def test_local_workspace_protected_paths_stay_readable_and_siblings_writable(
    tmp_path: Path,
):
    hook, _config = _seed_git_dir(tmp_path)
    issuer, handle = await provision(tmp_path, protected_paths=(".git",))

    read_intent, read_grant = authorization(
        issuer, handle, "read", path=".git/hooks/pre-commit"
    )
    assert (
        await handle.filesystem.read_bytes(
            ".git/hooks/pre-commit", intent=read_intent, grant=read_grant
        )
        == b"#!/bin/sh\n"
    )
    stat_intent, stat_grant = authorization(issuer, handle, "read", path=".git/config")
    assert (
        await handle.filesystem.stat(
            ".git/config", intent=stat_intent, grant=stat_grant
        )
    ).is_file is True
    list_intent, list_grant = authorization(issuer, handle, "list", path=".git/hooks")
    listed = await handle.filesystem.list_paths(
        ".git/hooks", intent=list_intent, grant=list_grant
    )
    assert [value.path for value in listed] == [
        "/workspace/.git/hooks/pre-commit" if sys.platform == "linux" else str(hook)
    ]

    # ".git" 受保护不能误伤 ".gitignore" 这类同前缀兄弟路径。
    for path in (".gitignore", "src/main.py", ".github/workflows/ci.yml"):
        intent, grant = authorization(issuer, handle, "create", path=path)
        await handle.filesystem.write_bytes(path, b"ok", intent=intent, grant=grant)
        assert (tmp_path / path).read_bytes() == b"ok"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges")
@pytest.mark.asyncio
async def test_local_workspace_protects_paths_reached_through_symlinks(
    tmp_path: Path,
):
    hooks = tmp_path / ".git" / "hooks"
    hooks.mkdir(parents=True)
    (tmp_path / "link").symlink_to(hooks, target_is_directory=True)
    issuer, handle = await provision(
        tmp_path, protected_paths=(".git/hooks",), allow_symlinks=True
    )
    intent, grant = authorization(issuer, handle, "create", path="link/pre-commit")

    with pytest.raises(PermissionError, match="symlinks"):
        await handle.filesystem.write_bytes(
            "link/pre-commit", b"evil", intent=intent, grant=grant
        )

    assert not (hooks / "pre-commit").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges")
@pytest.mark.asyncio
async def test_local_workspace_protects_a_symlinked_protected_entry_itself(
    tmp_path: Path,
):
    real_hooks = tmp_path / "real_git" / "hooks"
    real_hooks.mkdir(parents=True)
    (tmp_path / ".git").symlink_to(tmp_path / "real_git", target_is_directory=True)
    issuer, handle = await provision(
        tmp_path, protected_paths=(".git/hooks",), allow_symlinks=True
    )
    intent, grant = authorization(
        issuer, handle, "create", path=".git/hooks/pre-commit"
    )

    # 解析后的真实路径是 real_git/hooks/pre-commit，不在策略里；
    # 但模型请求的字面路径命中 ".git/hooks"，仍须拒绝。
    with pytest.raises(PermissionError, match="symlinks"):
        await handle.filesystem.write_bytes(
            ".git/hooks/pre-commit", b"evil", intent=intent, grant=grant
        )

    assert not (real_hooks / "pre-commit").exists()


@pytest.mark.asyncio
async def test_local_workspace_without_protected_paths_keeps_git_writable(
    tmp_path: Path,
):
    hook, _config = _seed_git_dir(tmp_path)
    issuer, handle = await provision(tmp_path)
    intent, grant = authorization(issuer, handle, "write", path=".git/hooks/pre-commit")

    await handle.filesystem.write_bytes(
        ".git/hooks/pre-commit", b"#!/bin/sh\necho ok\n", intent=intent, grant=grant
    )

    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["timeout", "cancel"])
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_local_process_stdin_backpressure_is_bounded_and_reaped(tmp_path, stop):
    import signal
    import sys

    issuer, handle = await provision(tmp_path, allowed_executables=(sys.executable,))
    pid_path = tmp_path / "child.pid"
    argv = (
        sys.executable,
        "-S",
        "-c",
        "import os,time; from pathlib import Path; "
        "Path('child.pid').write_text(str(os.getpid())); time.sleep(30)",
    )
    request = ProcessRequest(
        argv=argv,
        cwd="/workspace",
        stdin=b"x" * 4_000_000,
        timeout_seconds=0.3 if stop == "timeout" else 2,
    )
    intent, grant = authorization(
        issuer,
        handle,
        "process.run",
        path=request.cwd,
        executable=argv[0],
        argv=argv,
        metadata={"process_request_digest": request.digest()},
    )
    task = asyncio.create_task(handle.process.run(request, intent=intent, grant=grant))
    try:
        async with asyncio.timeout(1):
            while not pid_path.exists():
                await asyncio.sleep(0.01)
        pid = int(pid_path.read_text())
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        else:
            result = await asyncio.wait_for(task, 2)
            assert result.timed_out
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        # Cleanup must release the process slot for the next command as well.
        next_request = ProcessRequest(
            argv=(sys.executable, "-S", "-c", "print('alive')"), cwd="/workspace"
        )
        next_intent, next_grant = authorization(
            issuer,
            handle,
            "process.run",
            path=next_request.cwd,
            executable=sys.executable,
            argv=next_request.argv,
        )
        result = await asyncio.wait_for(
            handle.process.run(next_request, intent=next_intent, grant=next_grant), 2
        )
        assert result.stdout.strip() == b"alive"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if pid_path.exists():
            try:
                os.kill(int(pid_path.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        await handle.destroy()


@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_local_process_may_close_stdin_before_consuming_input(tmp_path):
    import sys

    issuer, handle = await provision(tmp_path, allowed_executables=(sys.executable,))
    request = ProcessRequest(
        argv=(sys.executable, "-S", "-c", "print('done')"),
        cwd="/workspace",
        stdin=b"x" * 4_000_000,
    )
    intent, grant = authorization(
        issuer,
        handle,
        "process.run",
        path=request.cwd,
        executable=sys.executable,
        argv=request.argv,
        metadata={"process_request_digest": request.digest()},
    )
    try:
        result = await handle.process.run(request, intent=intent, grant=grant)
        assert result.exit_code == 0
        assert result.stdout.strip() == b"done"
        assert not result.timed_out
    finally:
        await handle.destroy()


@pytest.mark.asyncio
async def test_http_network_mode_requires_matching_single_use_grant(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import network

    async def respond(request, policy):
        assert policy.deny_private_networks
        return NetworkResult(
            request_id="request_1", status_code=200, final_url=request.url, body=b"ok"
        )

    monkeypatch.setattr(network, "request_http", respond)
    issuer, handle = await provision(
        tmp_path,
        process_enabled=False,
        network=NetworkPolicy(mode=NetworkMode.HTTP_REQUESTS),
    )
    url = "https://example.com/one"
    request = NetworkRequest(url=url)
    intent, grant = authorization(
        issuer,
        handle,
        "network.request",
        network_host="example.com",
        network_port=443,
        metadata={"method": "GET", "url": url},
    )
    try:
        with pytest.raises(PermissionError, match="does not match"):
            await handle.network.request(
                NetworkRequest(url="https://example.com/two"), intent=intent, grant=grant
            )
        response = await handle.network.request(request, intent=intent, grant=grant)
        assert response.body == b"ok"
        with pytest.raises(PermissionError, match="already used"):
            await handle.network.request(request, intent=intent, grant=grant)
    finally:
        await handle.destroy()


@_SKIP_SANDBOX_PROCESS_IN_CI
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", [NetworkMode.NONE, NetworkMode.HTTP_REQUESTS, NetworkMode.UNRESTRICTED]
)
async def test_shell_network_mode_controls_real_connections(tmp_path, mode):
    async def respond(reader, writer):
        try:
            await reader.read(1)
            writer.write(b"network-ok")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        issuer, handle = await provision(
            tmp_path,
            network=NetworkPolicy(
                mode=mode, deny_private_networks=mode != NetworkMode.UNRESTRICTED
            ),
            allowed_executables=("python3",),
            max_output_bytes=4096,
            max_wall_time_seconds=10,
        )
        try:
            argv = (
                "python3",
                "-c",
                f"import socket; s=socket.create_connection(('127.0.0.1', {port}), timeout=2); s.sendall(b'x'); print(s.recv(64).decode())",
            )
            intent, grant = authorization(
                issuer,
                handle,
                "process.run",
                executable="python3",
                argv=argv,
                path="/workspace",
            )
            result = await handle.process.run(
                ProcessRequest(argv=argv, cwd="/workspace"), intent=intent, grant=grant
            )
            if mode == NetworkMode.UNRESTRICTED:
                assert result.exit_code == 0, result.stderr
                assert b"network-ok" in result.stdout
            else:
                assert result.exit_code != 0
                assert b"network-ok" not in result.stdout
        finally:
            await handle.destroy()
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy",
    [
        NetworkPolicy(mode=NetworkMode.ALLOWLIST),
        NetworkPolicy(mode=NetworkMode.UNRESTRICTED),
        NetworkPolicy(
            mode=NetworkMode.UNRESTRICTED,
            deny_private_networks=False,
            allowed_ports=(443,),
        ),
        NetworkPolicy(
            mode=NetworkMode.UNRESTRICTED,
            deny_private_networks=False,
            allow_listen=True,
        ),
    ],
)
async def test_local_shell_rejects_unenforceable_network_policies(tmp_path, policy):
    with pytest.raises(ValueError, match="network|networking"):
        await provision(tmp_path, network=policy)


@_SKIP_SANDBOX_PROCESS_IN_CI
@pytest.mark.asyncio
async def test_online_shell_keeps_file_isolation_and_denies_listening(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = tmp_path / "private.txt"
    sentinel.write_text("private")
    issuer, handle = await provision(
        workspace,
        network=NetworkPolicy(
            mode=NetworkMode.UNRESTRICTED, deny_private_networks=False
        ),
        allowed_executables=("python3",),
        max_output_bytes=4096,
    )
    try:
        code = f"import pathlib,socket\nfor op in [lambda: pathlib.Path({str(sentinel)!r}).read_text(), lambda: pathlib.Path({str(sentinel)!r}).write_text('changed'), lambda: socket.socket().bind(('127.0.0.1',0))]:\n try: op(); print('ESCAPED')\n except PermissionError: print('denied')"
        argv = ("python3", "-c", code)
        intent, grant = authorization(
            issuer,
            handle,
            "process.run",
            executable="python3",
            argv=argv,
            path="/workspace",
        )
        result = await handle.process.run(
            ProcessRequest(argv=argv, cwd="/workspace"), intent=intent, grant=grant
        )
        assert result.exit_code == 0, result.stderr
        assert result.stdout.splitlines() == [b"denied"] * 3
        assert sentinel.read_text() == "private"
    finally:
        await handle.destroy()


async def test_create_only_grant_preserves_existing_workspace_image(tmp_path):
    from sagents.v2.runtime.artifact.workspace_images import (
        bind_image_workspace,
        materialize_image_source,
    )
    from types import SimpleNamespace

    issuer, handle = await provision(tmp_path, process_enabled=False)
    source = {"type": "base64", "data": "YWJj", "media_type": "image/png"}
    with bind_image_workspace(SimpleNamespace(sandbox=handle, grant_issuer=issuer)):
        relative = await materialize_image_source(source)
        assert await materialize_image_source(source) == relative
    path = handle.filesystem.normalize_path(relative)
    intent, grant = authorization(issuer, handle, "create", path=path)
    with pytest.raises(FileExistsError):
        await handle.filesystem.write_bytes(path, b"replacement", intent=intent, grant=grant, overwrite=False)
    assert (tmp_path / relative).read_bytes() == b"abc"


@pytest.mark.asyncio
async def test_concurrent_quota_includes_other_runs_overwrites_and_deletes(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.resources import (
        LocalResourceBoundary,
    )

    (tmp_path / "original").write_bytes(b"1234")
    (tmp_path / "remove").write_bytes(b"xx")
    issuer, first = await provision(tmp_path, max_total_bytes=10)
    other_issuer, second = await provision(tmp_path, max_total_bytes=10)
    scans = 0
    measure = LocalResourceBoundary.disk_bytes

    def count_scan(boundary, **kwargs):
        nonlocal scans
        scans += 1
        return measure(boundary, **kwargs)

    monkeypatch.setattr(LocalResourceBoundary, "disk_bytes", count_scan)

    async def change(handle, operation, path, data=b""):
        key = issuer if handle is first else other_issuer
        intent, grant = authorization(key, handle, operation, path=path)
        if operation == "delete":
            return await handle.filesystem.delete(path, intent=intent, grant=grant)
        return await handle.filesystem.write_bytes(path, data, intent=intent, grant=grant)

    try:
        results = await asyncio.gather(
            change(first, "create", "one", b"1234"),
            change(second, "write", "original", b"1"),
            change(first, "delete", "remove"),
            change(second, "create", "two", b"12345"),
            change(first, "create", "overflow", b"!"),
            return_exceptions=True,
        )
        assert not any(isinstance(r, BaseException) for r in results[:4]), results
        assert isinstance(results[4], ValueError) and "max_total_bytes" in str(results[4])
        assert scans == 4  # Each write checks current usage. Deletes need no scan.
        assert (await first.status()).total_file_bytes == 10
        assert not (tmp_path / "overflow").exists()

        # Direct host/MCP edits need no sandbox notification.
        (tmp_path / "two").unlink()
        await change(first, "create", "three", b"12")
        (tmp_path / "external").write_bytes(b"xyz")
        with pytest.raises(ValueError, match="max_total_bytes"):
            await change(second, "create", "four", b"x")
    finally:
        await first.destroy()
        await second.destroy()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before, after, allowed",
    [(b"", b"12345", False), (b"1", b"12345", False), (b"12345", b"1", True)],
    ids=["create", "grow-in-place", "shrink-in-place"],
)
async def test_queued_write_counts_external_changes(tmp_path, before, after, allowed):
    external = tmp_path / "nested" / "host-file"
    external.parent.mkdir()
    if before:
        external.write_bytes(before)
    issuer, handle = await provision(tmp_path, max_total_bytes=10)

    async def create(name, data):
        intent, grant = authorization(issuer, handle, "create", path=name)
        return await handle.filesystem.write_bytes(name, data, intent=intent, grant=grant)

    async def first_writer():
        await create("first", b"1234")
        # The next waiter cannot resume until this task yields. Simulate a
        # host edit outside the file API after the first write has settled.
        external.write_bytes(after)

    try:
        first, second = await asyncio.gather(
            first_writer(), create("second", b"123"), return_exceptions=True
        )
        assert first is None, first
        if allowed:
            assert not isinstance(second, BaseException), second
            assert (tmp_path / "second").read_bytes() == b"123"
        else:
            assert isinstance(second, ValueError) and "max_total_bytes" in str(second)
            assert not (tmp_path / "second").exists()
        assert (await handle.status()).total_file_bytes == 4 + len(after) + (3 if allowed else 0)
    finally:
        await handle.destroy()


@pytest.mark.asyncio
async def test_cancelled_write_cannot_release_quota_before_worker_finishes(tmp_path, monkeypatch):
    from threading import Event

    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files

    issuer, handle = await provision(tmp_path, max_total_bytes=6)
    started, release = Event(), Event()
    write = files.write

    def delayed(root, relative, data, **options):
        if relative.name == "one":
            started.set()
            assert release.wait(5)
        return write(root, relative, data, **options)

    monkeypatch.setattr(files, "write", delayed)

    async def create(path):
        intent, grant = authorization(issuer, handle, "create", path=path)
        await handle.filesystem.write_bytes(path, b"1234", intent=intent, grant=grant)

    first = asyncio.create_task(create("one"))
    second = None
    try:
        assert await asyncio.to_thread(started.wait, 3)
        first.cancel()
        second = asyncio.create_task(create("two"))
        await asyncio.sleep(0)
        assert not first.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(ValueError, match="max_total_bytes"):
            await second
        assert not (tmp_path / "two").exists()
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        await handle.destroy()


@pytest.mark.asyncio
async def test_partial_write_forces_recount_for_queued_writer(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files

    issuer, handle = await provision(tmp_path, max_total_bytes=6)
    original = files.write

    def partial_write(root, relative, data, **options):
        if relative.name == "first":
            original(root, relative, data[:3], **options)
            raise OSError("partial write")
        return original(root, relative, data, **options)

    monkeypatch.setattr(files, "write", partial_write)

    async def create(path):
        intent, grant = authorization(issuer, handle, "create", path=path)
        return await handle.filesystem.write_bytes(path, b"1234", intent=intent, grant=grant)

    try:
        first, second = await asyncio.gather(create("first"), create("second"), return_exceptions=True)
        assert isinstance(first, OSError)
        assert isinstance(second, ValueError) and "max_total_bytes" in str(second)
        assert (tmp_path / "first").read_bytes() == b"123"
        assert not (tmp_path / "second").exists()
    finally:
        await handle.destroy()


@pytest.mark.asyncio
@_SKIP_SANDBOX_PROCESS_IN_CI
async def test_shell_changes_invalidate_queued_quota_checks(tmp_path, monkeypatch):
    issuer, handle = await provision(tmp_path, max_total_bytes=6, allowed_executables=("sh",))
    boundary = handle.filesystem.row.boundary
    original = boundary.measure_disk_bytes
    measured, resume = asyncio.Event(), asyncio.Event()

    async def pause_first():
        size = await original()
        if not measured.is_set():
            measured.set()
            await resume.wait()
        return size

    monkeypatch.setattr(boundary, "measure_disk_bytes", pause_first)

    async def create(path):
        intent, grant = authorization(issuer, handle, "create", path=path)
        return await handle.filesystem.write_bytes(path, b"12", intent=intent, grant=grant)

    writes = asyncio.gather(create("first"), create("second"), return_exceptions=True)
    try:
        await asyncio.wait_for(measured.wait(), 5)
        request = ProcessRequest(argv=("sh", "-c", "printf abc > from-shell"), cwd="/workspace")
        intent, grant = authorization(
            issuer, handle, "process.run", path=request.cwd, executable="sh", argv=request.argv
        )
        result = await handle.process.run(request, intent=intent, grant=grant)
        assert result.exit_code == 0, result.stderr
        resume.set()
        first, second = await writes
        assert not isinstance(first, BaseException)
        assert isinstance(second, ValueError) and "max_total_bytes" in str(second)
        assert (await handle.status()).total_file_bytes == 5
    finally:
        resume.set()
        await writes
        await handle.destroy()


def test_workspace_usage_counts_only_regular_files_and_propagates_scan_errors(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.files import (
        workspace_usage,
    )

    root = tmp_path / "root"
    root.mkdir()
    (root / "inside").write_bytes(b"abc")
    (tmp_path / "outside").write_bytes(b"longer")
    (root / "link").symlink_to(tmp_path / "outside")
    (root / "loop").symlink_to(tmp_path)
    assert workspace_usage(root) == (1, 3)

    def failed_walk(*args, onerror, **kwargs):
        onerror(PermissionError("unreadable subtree"))

    monkeypatch.setattr(os, "fwalk", failed_walk)
    with pytest.raises(PermissionError, match="unreadable subtree"):
        workspace_usage(root)


@pytest.mark.asyncio
@pytest.mark.parametrize("before, after, replacement, allowed", [
    (b"1234", b"1", b"123456", False),
    (b"1", b"1234", b"1234", True),
])
async def test_overwrite_quota_uses_same_scan_after_shell_resize(
    tmp_path, monkeypatch, before, after, replacement, allowed,
):
    target = tmp_path / "nested" / "a"
    target.parent.mkdir()
    target.write_bytes(before)
    (tmp_path / "a").write_bytes(b"12")
    issuer, handle = await provision(tmp_path, max_total_bytes=6)
    fs = handle.filesystem
    measure = fs.row.boundary.measure_disk_bytes
    scans = 0

    async def resize(*args, **kwargs):
        nonlocal scans
        scans += 1
        size = await measure(*args, **kwargs)
        if scans == 1:
            with fs.row.accounting.process():
                target.write_bytes(after)
        return size

    monkeypatch.setattr(fs.row.boundary, "measure_disk_bytes", resize)
    try:
        intent, grant = authorization(issuer, handle, "write", path="nested/a")
        write = fs.write_bytes("nested/a", replacement, intent=intent, grant=grant)
        if allowed:
            await write
        else:
            with pytest.raises(ValueError, match="max_total_bytes"):
                await write
        assert scans == 2
        assert target.read_bytes() == (replacement if allowed else after)
        assert (await handle.status()).total_file_bytes <= 6
    finally:
        await handle.destroy()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["write", "delete"])
@pytest.mark.parametrize("success", [True, False])
async def test_cancelled_mutation_reports_actual_outcome(tmp_path, monkeypatch, operation, success):
    from threading import Event
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files

    target = tmp_path / "a"
    target.write_bytes(b"old")
    issuer, handle = await provision(tmp_path)
    fs = handle.filesystem
    initial = fs.row.revision
    changes = []
    fs.on_workspace_change = changes.append
    started, resume = Event(), Event()
    original = getattr(files, operation)

    def delayed(*args, **kwargs):
        started.set()
        assert resume.wait(5)
        if not success:
            raise OSError("worker failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(files, operation, delayed)
    intent, grant = authorization(issuer, handle, operation, path="a")
    mutation = (fs.delete("a", intent=intent, grant=grant) if operation == "delete"
                else fs.write_bytes("a", b"new", intent=intent, grant=grant))
    task = asyncio.create_task(mutation)
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fs.row.revision == initial + int(success)
        assert changes == (["a"] if success else [])
        if success and operation == "delete":
            assert not target.exists()
        else:
            assert target.read_bytes() == (b"new" if success else b"old")
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        await handle.destroy()


@pytest.mark.asyncio
async def test_overwrite_quota_handles_case_insensitive_paths(tmp_path):
    target = tmp_path / "Nested" / "File"
    target.parent.mkdir()
    target.write_bytes(b"1234")
    if not (tmp_path / "nested" / "file").exists():
        pytest.skip("requires a case-insensitive filesystem")
    issuer, handle = await provision(tmp_path, max_total_bytes=4)
    try:
        intent, grant = authorization(issuer, handle, "write", path="nested/file")
        await handle.filesystem.write_bytes("nested/file", b"abcd", intent=intent, grant=grant)
        assert target.read_bytes() == b"abcd"
    finally:
        await handle.destroy()


@pytest.mark.asyncio
async def test_independent_file_workers_can_overlap_with_quota_reservations(tmp_path, monkeypatch):
    from threading import Barrier
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files

    barrier = Barrier(2, timeout=3)
    original = files.write

    def synchronized(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(files, "write", synchronized)
    issuer, handle = await provision(tmp_path)

    async def create(path):
        intent, grant = authorization(issuer, handle, "create", path=path)
        await handle.filesystem.write_bytes(path, b"123", intent=intent, grant=grant)

    try:
        await asyncio.gather(create("one"), create("two"))
        assert (await handle.status()).total_file_bytes == 6
        assert not handle.filesystem.row.accounting._pending
    finally:
        await handle.destroy()
