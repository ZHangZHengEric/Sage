from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.contracts.errors import RuntimeErrorInfo
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.network import ShellNetworkBroker

from pathlib import Path

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.runtime.execution.sandbox import (
    FileOperation,
    FileSystemPolicy,
    InMemorySandboxProvider,
    LocalWorkspaceSandboxProvider,
    NetworkMode,
    NetworkPolicy,
    OperationIntent,
    ProcessPolicy,
    ProcessRequest,
    ResolvedSandboxSpec,
    ResourceLimits,
    SandboxGrantIssuer,
    SandboxState,
)
from sagents.v2.runtime.execution.sandbox.plugins.local.support.resources import LocalResourceBoundary

CONTEXT = RequestContext(
    actor=ActorRef(principal_id="test", principal_type=PrincipalType.USER)
)


def spec(root, **limits):
    return ResolvedSandboxSpec(
        spec_hash="sha256:resource-test",
        policy_hash="sha256:resource-policy",
        architecture="native",
        metadata={"host_workspace": str(root)},
        resources=ResourceLimits(require_hard_limits=False, **limits),
        filesystem=FileSystemPolicy(allowed_operations=frozenset(FileOperation)),
        process=ProcessPolicy(
            enabled=True,
            allow_shell=True,
            allowed_executables=("python", "bash"),
            allowed_env_names=("EXAMPLE",),
            max_wall_time_seconds=3,
        ),
    )


async def local(root, **limits):
    issuer = SandboxGrantIssuer()
    provider = LocalWorkspaceSandboxProvider(issuer.verification_key, command_path=os.pathsep.join((str(Path(sys.executable).parent), os.defpath)), read_paths=(sys.prefix,))
    handle = await provider.provision(
        spec(root, **limits), CONTEXT, run_id="resource-run"
    )
    return provider, issuer, handle


def authorize(issuer, handle, request):
    intent = OperationIntent(
        operation="process.run",
        run_id=handle.ref.owner_run_id,
        tool_call_id="resource-call",
        sandbox_id=handle.ref.sandbox_id,
        path=request.cwd,
        executable=request.argv[0],
        argv=request.argv,
        metadata={"process_request_digest": request.digest()},
    )
    return dict(
        intent=intent,
        grant=issuer.issue(
            ref=handle.ref, intent=intent, allowed_operations=frozenset({"process.run"})
        ),
    )


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), True])
def test_invalid_resource_values_are_rejected(value):
    with pytest.raises(ValidationError):
        ResourceLimits(memory_mb=value)


@pytest.mark.asyncio
async def test_simulation_does_not_claim_default_hard_limits(tmp_path):
    issuer = SandboxGrantIssuer()
    provider = InMemorySandboxProvider(issuer.verification_key)
    resolved = spec(tmp_path).model_copy(update={"resources": ResourceLimits()})
    with pytest.raises(SageV2Error, match="Required sandbox limits"):
        await provider.provision(resolved, CONTEXT, run_id="refuse")
    assert not provider._rows


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS admission")
async def test_macos_refuses_hard_limits_before_creating_resources(tmp_path):
    provider = LocalWorkspaceSandboxProvider(SandboxGrantIssuer().verification_key)
    resolved = spec(tmp_path).model_copy(update={"resources": ResourceLimits()})
    with pytest.raises(SageV2Error, match="Required sandbox limits"):
        await provider.provision(resolved, CONTEXT, run_id="refuse")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
@pytest.mark.parametrize(
    "change",
    [
        {"env": {"EXAMPLE": "changed"}},
        {"stdin": b"changed"},
        {"timeout_seconds": 10},
    ],
)
async def test_grant_cannot_be_reused_with_changed_execution_inputs(tmp_path, change):
    _, issuer, handle = await local(tmp_path)
    request = ProcessRequest(argv=("python", "-c", "print('allowed')"))
    with pytest.raises(PermissionError, match="signed intent"):
        await handle.process.run(
            request.model_copy(update=change), **authorize(issuer, handle, request)
        )


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
async def test_shell_cannot_read_or_write_outside_workspace_or_open_network(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = tmp_path / "outside.txt"
    sentinel.write_text("private")
    _, issuer, handle = await local(workspace)
    code = f"""
import pathlib, socket, os
for operation in [lambda: pathlib.Path({str(sentinel)!r}).read_text(),
                  lambda: pathlib.Path({str(sentinel)!r}).write_text('changed'),
                  lambda: pathlib.Path({"/System/Volumes/Data" + str(sentinel)!r}).read_text(),
                  lambda: os.link({str(sentinel)!r}, 'hardlink-escape'),
                  lambda: socket.create_connection(('127.0.0.1', 9), timeout=0.2)]:
    try:
        operation()
        print('ESCAPED')
    except PermissionError:
        print('denied')
pathlib.Path('inside.txt').write_text('allowed')
"""
    request = ProcessRequest(argv=("python", "-c", code))
    result = await handle.process.run(request, **authorize(issuer, handle, request))
    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines() == [b"denied"] * 5
    assert sentinel.read_text() == "private"
    assert (workspace / "inside.txt").read_text() == "allowed"


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "darwin", reason="native macOS resource supervision"
)
async def test_memory_overage_reports_details_and_next_process_recovers(tmp_path):
    _, issuer, handle = await local(tmp_path, memory_mb=64)
    request = ProcessRequest(
        argv=(
            "python",
            "-c",
            "import time; data=bytearray(128*1024*1024); time.sleep(2)",
        )
    )
    with pytest.raises(SageV2Error) as caught:
        await handle.process.run(request, **authorize(issuer, handle, request))
    assert caught.value.info.code == "sandbox.lost"
    assert caught.value.info.metadata["reason"] == "resource_limit_exceeded"
    assert caught.value.info.metadata["side_effect_state"] == "may_have_applied"
    assert caught.value.info.safe_to_resume
    assert (await handle.status()).state == SandboxState.LOST
    assert "memory_bytes" in caught.value.info.message
    request = ProcessRequest(argv=("python", "-c", "print('recovered')"))
    result = await handle.process.run(request, **authorize(issuer, handle, request))
    assert result.exit_code == 0
    assert b"recovered" in result.stdout
    assert (await handle.status()).state == SandboxState.READY
    await handle.destroy()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS CPU supervision")
async def test_macos_cpu_limit_throttles_a_busy_process(tmp_path):
    _, issuer, handle = await local(tmp_path, cpu_percent=20)
    request = ProcessRequest(
        argv=(
            "python",
            "-c",
            "import time\nstart=time.process_time(); until=time.monotonic()+1.2\nwhile time.monotonic()<until: pass\nprint(time.process_time()-start)",
        )
    )
    result = await handle.process.run(request, **authorize(issuer, handle, request))
    assert result.exit_code == 0, result.stderr
    # Allow startup/measurement bursts; this verifies actual throttling, not a hard guarantee.
    assert float(result.stdout) < 0.7


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "darwin", reason="native macOS resource supervision"
)
async def test_multiple_files_cannot_silently_exceed_standard_disk_limit(tmp_path):
    _, issuer, handle = await local(tmp_path, disk_mb=1)
    request = ProcessRequest(
        argv=(
            "python",
            "-c",
            "from pathlib import Path; [Path(str(i)).write_bytes(b'x'*700000) for i in range(2)]",
        )
    )
    with pytest.raises(SageV2Error, match="disk_mb|resource limit"):
        await handle.process.run(request, **authorize(issuer, handle, request))
    assert (await handle.status()).state == SandboxState.LOST


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native process lifecycle")
async def test_timeout_covers_blocked_stdin_and_terminate_rejects_queued_jobs(tmp_path):
    provider, issuer, handle = await local(tmp_path)
    request = ProcessRequest(
        argv=("python", "-c", "import time; time.sleep(2)"),
        stdin=b"x" * 2_000_000,
        timeout_seconds=0.15,
    )
    result = await handle.process.run(request, **authorize(issuer, handle, request))
    assert result.timed_out
    request = ProcessRequest(argv=("python", "-c", "import time; time.sleep(2)"))
    first = asyncio.create_task(
        handle.process.run(request, **authorize(issuer, handle, request))
    )
    await asyncio.sleep(0.1)
    second = asyncio.create_task(
        handle.process.run(request, **authorize(issuer, handle, request))
    )
    await asyncio.sleep(0)
    await handle.destroy()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[1], asyncio.CancelledError)
    assert not handle.process.row.queued_tasks
    assert not provider._rows[handle.ref.sandbox_id].active_tasks


def test_descriptor_io_rejects_symlinks_and_hardlinks_without_modifying_target(
    tmp_path,
):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files as local_files

    root = tmp_path / "work"
    root.mkdir()
    outside = tmp_path / "secret"
    outside.write_bytes(b"keep")
    (root / "symlink").symlink_to(outside)
    os.link(outside, root / "hardlink")
    for name in ("symlink", "hardlink"):
        with pytest.raises((PermissionError, OSError)):
            local_files.write(root, Path(name), b"bad", create=False)
        with pytest.raises((PermissionError, OSError)):
            local_files.read(root, Path(name), 100)
    assert outside.read_bytes() == b"keep"


def test_resource_changes_are_bound_to_desktop_policy_hash(tmp_path):
    from app.v2.desktop.backend.bindings import DesktopExecutionBindingProvider

    first = DesktopExecutionBindingProvider(tmp_path).sandbox_spec()
    second = DesktopExecutionBindingProvider(
        tmp_path,
        resources=ResourceLimits(
            cpu_percent=50, memory_mb=512, disk_mb=512, require_hard_limits=False
        ),
    ).sandbox_spec()
    assert first.policy_hash != second.policy_hash
    assert first.spec_hash != second.spec_hash
    assert second.resources.disk_mb == 512


def test_workspace_cannot_supply_an_unsandboxed_launch_utility(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import resources

    impostor = tmp_path / "bwrap"
    impostor.write_text("untrusted")
    monkeypatch.setattr(resources.shutil, "which", lambda name: str(impostor))
    with pytest.raises(PermissionError, match="outside the writable workspace"):
        resources._trusted_utility("bwrap", tmp_path)


def test_plugin_command_path_defaults_to_host_and_can_be_overridden(monkeypatch):
    monkeypatch.setenv("PATH", "/custom/bin:/usr/bin")
    assert LocalWorkspaceSandboxProvider(b"key").command_path == "/custom/bin:/usr/bin"
    assert (
        LocalWorkspaceSandboxProvider(
            b"key", command_path="/configured/bin"
        ).command_path
        == "/configured/bin"
    )


@pytest.mark.parametrize("path", ["", "relative/bin", "/bin:", "/bin:.", "/bin\x00"])
def test_plugin_command_path_rejects_ambiguous_directories(path):
    with pytest.raises(ValueError, match="command_path"):
        LocalWorkspaceSandboxProvider(b"key", command_path=path)


@pytest.mark.asyncio
@pytest.mark.parametrize("shell", [False, True])
@pytest.mark.parametrize("override", [False, True])
async def test_plugin_command_path_reaches_lookup_and_isolated_environment(
    tmp_path, monkeypatch, shell, override
):
    async def prepare(boundary):
        pass

    monkeypatch.setattr(LocalResourceBoundary, "prepare", prepare)
    issuer = SandboxGrantIssuer()
    provider = LocalWorkspaceSandboxProvider(
        issuer.verification_key, command_path="/configured/bin:/bin"
    )
    monkeypatch.setenv("PATH", "/host/bin")
    resolved = spec(tmp_path)
    resolved = resolved.model_copy(
        update={
            "process": resolved.process.model_copy(
                update={"allowed_env_names": ("PATH",)}
            )
        }
    )
    handle = await provider.provision(resolved, CONTEXT, run_id="path-run")
    expected_path = "/request/bin:/bin" if override else "/configured/bin:/bin"
    lookups = []

    def which(executable, *, path):
        lookups.append((executable, path))
        return "/configured/bin/" + executable

    monkeypatch.setattr(
        "sagents.v2.runtime.execution.sandbox.plugins.local.shutil.which", which
    )

    class CapturedCommand(Exception):
        pass

    def command(executable, argv, cwd, env):
        assert executable == "/configured/bin/" + ("bash" if shell else "python")
        assert env["PATH"] == expected_path
        raise CapturedCommand

    provider._rows[handle.ref.sandbox_id].boundary.command = command
    request = ProcessRequest(
        argv=("bash", "-c", "python --version") if shell else ("python", "--version"),
        env={"PATH": expected_path} if override else {},
    )
    with pytest.raises(CapturedCommand):
        await handle.process.run(request, **authorize(issuer, handle, request))
    assert lookups == [(request.argv[0], expected_path)]
    await handle.close()


def test_macos_seatbelt_reads_xcode_developer_roots(tmp_path):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.resources import _macos_developer_read_roots

    missing = tmp_path / "missing-xcode-select"
    selected = tmp_path / "xcode_select_link"
    selected.symlink_to("/Custom/Xcode.app/Contents/Developer")
    roots = _macos_developer_read_roots(
        environ={"DEVELOPER_DIR": "/opt/Xcode.app/Contents/Developer"},
        selected_link=selected,
    )
    assert "/Applications/Xcode.app/Contents" in roots
    assert "/Library/Developer/CommandLineTools" in roots
    assert "/opt/Xcode.app/Contents" in roots
    assert "/Custom/Xcode.app/Contents" in roots
    assert _macos_developer_read_roots(environ={}, selected_link=missing) == (
        "/Library/Developer/CommandLineTools",
        "/Applications/Xcode.app/Contents",
        "/Applications/Xcode-beta.app/Contents",
    )


def test_plugin_read_paths_default_empty_and_keep_absolute_dirs():
    assert LocalWorkspaceSandboxProvider(b"key").read_paths == ()
    provider = LocalWorkspaceSandboxProvider(
        b"key",
        read_paths=["/opt/host-runtime", "/opt/host-runtime", "/usr/local/tools"],
    )
    assert provider.read_paths == ("/opt/host-runtime", "/usr/local/tools")


@pytest.mark.parametrize(
    "paths",
    ["relative/dir", ["relative/dir"], ["/"], [""], ["/tmp\x00"], [" / "]],
)
def test_plugin_read_paths_reject_ambiguous_directories(paths):
    with pytest.raises(ValueError, match="read_paths"):
        LocalWorkspaceSandboxProvider(b"key", read_paths=paths)


def test_host_read_paths_skip_workspace_and_root(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside").mkdir()
    runtime = tmp_path / "Sample.app" / "Contents" / "Resources" / "sample-runtime"
    runtime.mkdir(parents=True)
    boundary = LocalResourceBoundary(
        SimpleNamespace(root=workspace),
        extra_read_paths=(
            str(runtime),
            str(workspace),
            str(workspace / "inside"),
            "/",
            str(tmp_path / "missing-runtime"),
        ),
    )
    assert boundary._host_read_paths() == (str(runtime.resolve()),)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
@pytest.mark.timeout(30)
async def test_system_python_starts_inside_macos_sandbox(tmp_path):
    import subprocess

    available = subprocess.run(
        ["/usr/bin/xcode-select", "-p"], capture_output=True, check=False
    )
    if available.returncode:
        pytest.skip("system Python requires installed developer tools")
    issuer = SandboxGrantIssuer()
    provider = LocalWorkspaceSandboxProvider(issuer.verification_key, command_path=os.pathsep.join((str(Path(sys.executable).parent), os.defpath)), read_paths=(sys.prefix,))
    selected = spec(tmp_path)
    # This checks interpreter access, not startup latency. Apple's launcher can
    # invoke xcodebuild on a cold machine, exceeding the resource tests' 3s cap.
    selected = selected.model_copy(update={
        "process": selected.process.model_copy(update={"max_wall_time_seconds": 20}),
    })
    handle = await provider.provision(selected, CONTEXT, run_id="resource-run")
    request = ProcessRequest(
        argv=("bash", "-c", "/usr/bin/python3 -c 'import json; print(json.dumps(123))'")
    )
    result = await handle.process.run(request, **authorize(issuer, handle, request))
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == b"123"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
async def test_preexisting_hard_link_is_rejected_before_execution(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = tmp_path / "secret"
    sentinel.write_bytes(b"keep")
    os.link(sentinel, workspace / "alias")
    with pytest.raises(PermissionError, match="hard link"):
        await local(workspace)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
async def test_readable_runtime_file_cannot_be_hardlinked_for_writing(
    tmp_path, monkeypatch
):
    import json

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sentinel = tmp_path / "runtime-file"
    sentinel.write_text("keep")
    provider, issuer, handle = await local(workspace)
    boundary = provider._rows[handle.ref.sandbox_id].boundary
    original = boundary.command

    def with_readable_runtime(*args):
        command, job, fds = original(*args)
        profile_index = command.index("-p") + 1
        command[profile_index] += (
            f"\n(allow file-read* (literal {json.dumps(str(sentinel))}))"
        )
        return command, job, fds

    monkeypatch.setattr(boundary, "command", with_readable_runtime)
    code = f"import pathlib, os\nprint(pathlib.Path({str(sentinel)!r}).read_text())\ntry: os.link({str(sentinel)!r}, 'alias')\nexcept PermissionError: print('denied')"
    request = ProcessRequest(argv=("python", "-c", code))
    result = await handle.process.run(request, **authorize(issuer, handle, request))
    assert result.stdout.splitlines() == [b"keep", b"denied"]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
async def test_sandbox_cannot_signal_an_unrelated_host_process(tmp_path):
    protected = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(10)"
    )
    try:
        _, issuer, handle = await local(tmp_path)
        code = f"import os, signal\ntry: os.kill({protected.pid}, signal.SIGTERM)\nexcept PermissionError: print('denied')"
        request = ProcessRequest(argv=("python", "-c", code))
        result = await handle.process.run(request, **authorize(issuer, handle, request))
        assert result.stdout.strip() == b"denied"
        assert protected.returncode is None
    finally:
        if protected.returncode is None:
            protected.terminate()
        await protected.wait()


@pytest.mark.parametrize("network_enabled", [False, True])
def test_linux_launch_pins_mounts_cgroups_and_loader_environment(
    tmp_path, monkeypatch, network_enabled
):
    import sagents.v2.runtime.execution.sandbox.plugins.local.support.resources as module

    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module, "_trusted_utility", lambda name, root: "/usr/bin/bwrap")
    monkeypatch.setattr(
        module, "_seccomp_filter", lambda **kwargs: os.open(os.devnull, os.O_RDONLY)
    )
    row = SimpleNamespace(
        root=tmp_path,
        spec=spec(tmp_path),
        ref=SimpleNamespace(sandbox_id="sandbox-test"),
    )
    boundary = LocalResourceBoundary(row)
    boundary.cgroup = tmp_path / "cgroup"
    boundary.cgroup.mkdir()
    boundary.scratch.mkdir()
    boundary.paths.home.mkdir()
    if network_enabled:
        row.spec = row.spec.model_copy(
            update={
                "network": NetworkPolicy(
                    mode=NetworkMode.UNRESTRICTED, deny_private_networks=False
                )
            }
        )
    environment = {"LD_PRELOAD": "/workspace/injection.so"}
    command, job, fds = boundary.command(
        "/usr/bin/python", ("-c", "pass"), tmp_path, environment
    )
    try:
        assert str(job) == command[4]
        assert command[2] == "-c"  # No mutable workspace helper before isolation.
        assert "--unshare-all" in command and "--cap-drop" in command
        assert command.index("--unshare-user") < command.index("--disable-userns")
        assert "--disable-userns" in command
        assert "--seccomp" in command
        assert ("--share-net" in command) is network_enabled
        if network_enabled:
            assert command.index("--share-net") > command.index("--unshare-all")
            assert "/etc/resolv.conf" in command
        assert command.count("--bind-fd") == 4
        assert len(fds) == 5 and len(set(fds)) == 5
        assert command.count("--remount-ro") == 3
        assert command[command.index("--dev-bind") + 1] == "/dev/null"
        assert command.index("--dev-bind") < command.index("--remount-ro")
        assert "LD_PRELOAD" not in environment
        assert command.index("LD_PRELOAD") > command.index("--setenv")
    finally:
        for fd in fds:
            os.close(fd)


@pytest.mark.parametrize("mode", [NetworkMode.ALLOWLIST, NetworkMode.PROXY])
def test_linux_proxy_launch_retains_network_namespace_and_delays_loader_environment(
    tmp_path, monkeypatch, mode
):
    import base64
    import json
    import sagents.v2.runtime.execution.sandbox.plugins.local.support.resources as module
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.network import LINUX_PROXY_LAUNCH

    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module, "_trusted_utility", lambda name, root: "/usr/bin/bwrap")
    filters = []

    def export_filter(**kwargs):
        filters.append(kwargs)
        return os.open(os.devnull, os.O_RDONLY)

    monkeypatch.setattr(module, "_seccomp_filter", export_filter)
    resolved = spec(tmp_path).model_copy(
        update={
            "network": NetworkPolicy(
                mode=mode,
                allowed_hosts=("example.com",),
                proxy_url="http://proxy.test:8080"
                if mode == NetworkMode.PROXY
                else None,
            )
        }
    )
    row = SimpleNamespace(
        root=tmp_path, spec=resolved, ref=SimpleNamespace(sandbox_id="proxy-test")
    )
    boundary = LocalResourceBoundary(row)
    boundary.scratch.mkdir()
    boundary.paths.home.mkdir()
    setattr(boundary, 'network_broker', SimpleNamespace(
        socket_path=tmp_path / "broker.sock", token="run-token"
    ))
    environment = {"LD_PRELOAD": "/workspace/injection.so", "PYTHONPATH": "/workspace"}
    command, _, fds = boundary.command(
        "/bin/sh", ("-c", "echo ok"), tmp_path, environment
    )
    try:
        assert "--unshare-all" in command
        assert "--share-net" not in command
        assert str(cast('ShellNetworkBroker', boundary.network_broker).socket_path) in command
        assert "/sage-egress.sock" in command
        assert filters == [
            {"network_enabled": True, "proxy_bridge": True},
            {"network_enabled": True},
        ]
        assert command[
            command.index(LINUX_PROXY_LAUNCH) - 2 : command.index(LINUX_PROXY_LAUNCH)
        ] == ["-I", "-c"]
        index = command.index(LINUX_PROXY_LAUNCH)
        payload = json.loads(command[index + 4])
        assert payload["LD_PRELOAD"] == "/workspace/injection.so"
        assert payload["PYTHONPATH"] == "/workspace"
        assert base64.b64decode(command[index + 3]) == b""
        assert command.count("--setenv") == 0
        assert "LD_PRELOAD" not in environment
    finally:
        for fd in fds:
            os.close(fd)


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux" or not os.getenv("SAGE_TEST_CGROUP_ROOT"),
    reason="requires dedicated Linux cgroup v2 and XFS project-quota workspace",
)
async def test_linux_kernel_limits_and_escaped_descendant_cleanup():
    root = Path(os.environ["SAGE_TEST_QUOTA_WORKSPACE"])
    issuer = SandboxGrantIssuer()
    provider = LocalWorkspaceSandboxProvider(
        issuer.verification_key,
        linux_cgroup_root=os.environ["SAGE_TEST_CGROUP_ROOT"],
        linux_quota_mount=os.environ["SAGE_TEST_QUOTA_MOUNT"],
        linux_execution_uid=int(os.environ["SAGE_TEST_EXECUTION_UID"]),
        linux_execution_gid=int(os.environ["SAGE_TEST_EXECUTION_GID"]),
    )
    resolved = spec(root).model_copy(
        update={"resources": ResourceLimits(cpu_percent=25, memory_mb=64, disk_mb=8)}
    )
    handle = await provider.provision(resolved, CONTEXT, run_id="kernel-test")
    row = provider._rows[handle.ref.sandbox_id]
    try:
        assert (cast(Path, row.boundary.cgroup) / "cpu.max").read_text().strip() == "25000 100000"
        assert (cast(Path, row.boundary.cgroup) / "memory.max").read_text().strip() == str(
            64 * 1024**2
        )
        request = ProcessRequest(
            argv=(
                "python",
                "-c",
                "import os, stat\n"
                "for entry in os.listdir('/proc/self/fd'):\n"
                " try: mode=os.fstat(int(entry)).st_mode\n"
                " except OSError: continue\n"
                " assert not stat.S_ISDIR(mode), 'inherited directory FD'\n"
                "print('closed')",
            )
        )
        descriptor_result = await handle.process.run(
            request, **authorize(issuer, handle, request)
        )
        assert descriptor_result.stdout.strip() == b"closed"
        request = ProcessRequest(argv=("python", "-c", "data=bytearray(256*1024*1024)"))
        result = await handle.process.run(request, **authorize(issuer, handle, request))
        assert result.exit_code != 0
        request = ProcessRequest(
            argv=(
                "python",
                "-c",
                "import time; until=time.monotonic()+1.5\nwhile time.monotonic()<until: pass",
            )
        )
        await handle.process.run(request, **authorize(issuer, handle, request))
        stats = dict(
            line.split()
            for line in (cast(Path, row.boundary.cgroup) / "cpu.stat").read_text().splitlines()
        )
        assert int(stats["nr_throttled"]) > 0
        request = ProcessRequest(
            argv=(
                "python",
                "-c",
                "from pathlib import Path; [Path(str(i)).write_bytes(b'x'*3000000) for i in range(4)]",
            )
        )
        disk_result = await handle.process.run(
            request, **authorize(issuer, handle, request)
        )
        assert disk_result.exit_code != 0
        for index in range(4):
            (root / str(index)).unlink(missing_ok=True)
        request = ProcessRequest(argv=("bash", "-c", "unshare -Ur true"))
        namespace_result = await handle.process.run(
            request, **authorize(issuer, handle, request)
        )
        assert namespace_result.exit_code != 0
        request = ProcessRequest(
            argv=(
                "python",
                "-c",
                "import os, fcntl, struct\nfd=os.open('/workspace', os.O_RDONLY)\ndata=bytearray(fcntl.ioctl(fd, 0x801c581f, bytes(28)))\nstruct.pack_into('=I', data, 0, struct.unpack_from('=I', data)[0] & ~0x200)\ntry: fcntl.ioctl(fd, 0x401c5820, data)\nexcept PermissionError: print('denied')",
            )
        )
        inheritance_result = await handle.process.run(
            request, **authorize(issuer, handle, request)
        )
        assert inheritance_result.stdout.strip() == b"denied"
        request = ProcessRequest(
            argv=(
                "python",
                "-c",
                "import socket\ntry: socket.socket(socket.AF_UNIX)\nexcept PermissionError: print('denied')",
            )
        )
        socket_result = await handle.process.run(
            request, **authorize(issuer, handle, request)
        )
        assert socket_result.stdout.strip() == b"denied"
        request = ProcessRequest(
            argv=(
                "bash",
                "-c",
                "setsid sh -c 'touch /workspace/started; sleep 1; touch /workspace/escaped' >/dev/null 2>&1 & while [ ! -f /workspace/started ]; do sleep 0.01; done",
            )
        )
        await handle.process.run(request, **authorize(issuer, handle, request))
        assert (root / "started").exists()
        await asyncio.sleep(1.2)
        assert not (root / "escaped").exists()
    finally:
        await handle.destroy()
        await provider.purge_terminated(handle.ref)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt")
async def test_configured_command_path_resolves_short_names_inside_shell(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    executable = tools / "sage-path-probe"
    executable.write_text("#!/bin/sh\nprintf 'configured-path'\n")
    executable.chmod(0o755)
    issuer = SandboxGrantIssuer()
    provider = LocalWorkspaceSandboxProvider(
        issuer.verification_key, command_path=f"{tools}:/usr/bin:/bin"
    )
    resolved = spec(tmp_path)
    resolved = resolved.model_copy(
        update={
            "process": resolved.process.model_copy(
                update={"allowed_executables": ("sage-path-probe", "sh")}
            )
        }
    )
    handle = await provider.provision(resolved, CONTEXT, run_id="native-path-run")
    try:
        for argv in (("sage-path-probe",), ("sh", "-c", "sage-path-probe")):
            request = ProcessRequest(argv=argv)
            result = await handle.process.run(
                request, **authorize(issuer, handle, request)
            )
            assert result.exit_code == 0, result.stderr
            assert result.stdout == b"configured-path"
    finally:
        await handle.close()


@pytest.mark.asyncio
async def test_quota_checks_at_provision_and_finish_use_a_worker(tmp_path, monkeypatch):
    from threading import get_ident

    caller = get_ident()
    original = LocalResourceBoundary.disk_bytes
    calls = []

    def disk_bytes(boundary, **options):
        assert get_ident() != caller
        calls.append(True)
        return original(boundary, **options)

    monkeypatch.setattr(LocalResourceBoundary, "disk_bytes", disk_bytes)
    _, _, handle = await local(tmp_path)
    try:
        (tmp_path / "artifact.txt").write_text("result")
        await handle.filesystem.row.boundary.finish(SimpleNamespace(pid=-1))
        assert len(calls) == 2
    finally:
        await handle.destroy()


@pytest.mark.asyncio
async def test_cancelled_shell_finish_still_records_a_quota_violation(tmp_path, monkeypatch):
    _, _, handle = await local(tmp_path, disk_mb=1)
    boundary = handle.filesystem.row.boundary
    started, resume = asyncio.Event(), asyncio.Event()

    async def measure():
        started.set()
        await resume.wait()
        return 2 * 1024**2

    monkeypatch.setattr(boundary, "measure_disk_bytes", measure)
    finish = asyncio.create_task(boundary.finish(SimpleNamespace(pid=-1)))
    try:
        await started.wait()
        finish.cancel()
        await asyncio.sleep(0)
        assert not finish.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await finish
        assert (await handle.status()).state == SandboxState.LOST
    finally:
        resume.set()
        await asyncio.gather(finish, return_exceptions=True)
        await handle.destroy()


@pytest.mark.asyncio
async def test_lifecycle_inspection_reads_revision_without_listing_files(tmp_path, monkeypatch):
    from sagents.v2.runtime.execution.lifecycle import ExecutionBindingLifecycleCoordinator
    from sagents.v2.runtime.execution.sandbox.plugins.local.support import files

    provider, _, handle = await local(tmp_path)
    try:
        (tmp_path / "artifact.txt").write_text("result")
        snapshot = await handle.status()
        assert snapshot.file_count == 1 and snapshot.total_file_bytes == 6

        def must_not_scan(root):
            pytest.fail(f"scanned {root} for sandbox state and revision")

        monkeypatch.setattr(files, "workspace_usage", must_not_scan)
        lifecycle = ExecutionBindingLifecycleCoordinator(
            sandbox_provider=provider, session_store=None, job_runtime=None,
        )
        assert await lifecycle._inspect_state(handle.ref) == (snapshot.state, snapshot.revision)
    finally:
        await handle.destroy()


@pytest.mark.asyncio
async def test_existing_workspace_quota_failure_is_typed_and_preserves_artifacts(tmp_path):
    from sagents.v2.contracts.errors import ErrorCategory
    from sagents.v2.i18n import localize_error

    artifact = tmp_path / "video.mp4"
    artifact.write_bytes(b"x" * (2 * 1024**2))
    with pytest.raises(SageV2Error) as caught:
        await local(tmp_path, disk_mb=1)
    error = caught.value.info
    assert error.code == "sandbox.workspace_quota_exceeded"
    assert error.category == ErrorCategory.RESOURCE_LOST
    assert error.metadata["side_effect_state"] == "not_applied"
    assert error.metadata["used_bytes"] >= 2 * 1024**2
    assert error.message_params["limit_mb"] == 1
    assert "沙箱磁盘配额" in localize_error(error, "zh").message
    assert artifact.stat().st_size == 2 * 1024**2


@pytest.mark.asyncio
async def test_monitor_failure_retains_cause_and_finish_reports_resource_loss(tmp_path):
    provider, _, handle = await local(tmp_path)
    row = handle.filesystem.row
    boundary = row.boundary

    def broken_children(**kwargs):
        raise RuntimeError("resource query unavailable")

    boundary._root_processes[123] = SimpleNamespace(children=broken_children)
    try:
        with pytest.raises(RuntimeError, match="resource query unavailable"):
            await boundary._monitor()
        assert row.state == SandboxState.LOST
        assert cast('RuntimeErrorInfo', row.failure).metadata["reason"] == "resource_monitor_failed"
        assert "resource query unavailable" in cast('RuntimeErrorInfo', row.failure).message
        with pytest.raises(SageV2Error) as caught:
            await boundary.finish(SimpleNamespace(pid=123))
        assert caught.value.info.metadata["reason"] == cast('RuntimeErrorInfo', row.failure).metadata["reason"]
        assert caught.value.info.safe_to_resume
        assert caught.value.info.metadata["process_settled"] is True
        assert caught.value.info.metadata["side_effect_state"] == "may_have_applied"
        with pytest.raises(SageV2Error) as admission:
            provider._require_ready(row)
        assert admission.value.info.metadata["side_effect_state"] == "not_applied"
        assert admission.value.info.safe_to_resume
    finally:
        boundary._root_processes.clear()
        await handle.destroy()


@pytest.mark.asyncio
async def test_process_recovery_is_bounded_and_preserves_diagnostics(tmp_path, monkeypatch):
    provider, _, handle = await local(tmp_path)
    row = handle.filesystem.row
    boundary = row.boundary
    boundary._mark_lost("resource query unavailable", reason="resource_monitor_failed")
    calls = []

    def broken_probe():
        calls.append(1)
        raise PermissionError("sysctl denied during recovery")

    monkeypatch.setattr(boundary, "check_recovery", broken_probe)
    await provider._recover_process(row)
    await provider._recover_process(row)
    assert calls == [1]
    with pytest.raises(SageV2Error) as caught:
        provider._require_ready(row)
    assert caught.value.info.safe_to_resume
    assert "sysctl denied during recovery" in caught.value.info.message
    assert caught.value.info.metadata["recovery_attempts"] == 1
    assert caught.value.info.metadata["available_capabilities"] == ["filesystem"]
    await handle.destroy()


@pytest.mark.asyncio
async def test_process_recovery_only_admits_future_work(tmp_path, monkeypatch):
    provider, _, handle = await local(tmp_path)
    row = handle.filesystem.row
    row.boundary._mark_lost("memory limit exceeded", reason="resource_limit_exceeded")
    probes = []
    monkeypatch.setattr(row.boundary, "check_recovery", lambda: probes.append(1))
    await provider._recover_process(row)
    assert probes == [1]
    assert row.state == SandboxState.READY
    assert row.failure is None
    assert row.recovery_attempts == 1
    assert not row.active_tasks
    await handle.destroy()


@pytest.mark.asyncio
async def test_only_overlapping_monitors_share_workspace_scans(tmp_path):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.accounting import workspace_accounting

    accounting = workspace_accounting(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def scan():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return 42

    async def fresh():
        return 99

    first = asyncio.create_task(accounting.monitor_usage(scan))
    await started.wait()
    second = asyncio.create_task(workspace_accounting(tmp_path).monitor_usage(scan))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    # A pending background measurement must not delay or satisfy a write.
    async with accounting.lock:
        assert await asyncio.wait_for(accounting.usage(fresh), 1) == 99
    other = tmp_path / "other"
    other.mkdir()
    assert await asyncio.wait_for(workspace_accounting(other).monitor_usage(fresh), 1) == 99
    release.set()
    assert await second == 42
    assert calls == 1
    assert await accounting.monitor_usage(fresh) == 99

    async def fail():
        raise OSError("scan failed")

    with pytest.raises(OSError, match="scan failed"):
        await accounting.monitor_usage(fail)
    assert await accounting.monitor_usage(fresh) == 99


def test_workspace_usage_checks_links_during_admission(tmp_path):
    from sagents.v2.runtime.execution.sandbox.plugins.local.support.files import workspace_usage

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    original = tmp_path / "original"
    original.write_bytes(b"data")
    (workspace / "symlink").symlink_to(original)
    assert workspace_usage(workspace, reject_hardlinks=True) == (0, 0)
    os.link(original, workspace / "alias")
    with pytest.raises(PermissionError, match="hard link"):
        workspace_usage(workspace, reject_hardlinks=True)
