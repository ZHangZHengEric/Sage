"""Native local execution boundaries. macOS accounting is explicitly best effort.

Linux requires an administrator-delegated cgroup v2 subtree and an XFS
workspace with project quota enforcement already enabled. Sage never mounts
filesystems or invokes sudo. Missing controls are fatal, never a host fallback.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import os
import shutil
import struct
import sys
import time
from pathlib import Path

from sagents.v2.concurrency import bounded_to_thread, settle_operation
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error

from sagents.v2.runtime.execution.sandbox.contracts import FileOperation, NetworkMode
from sagents.v2.runtime.execution.sandbox.plugins.local.support.files import workspace_usage
from sagents.v2.runtime.execution.sandbox.plugins.local.support.network import (
    LINUX_PROXY_LAUNCH,
    ShellNetworkBroker,
    validate_shell_network,
)
from sagents.v2.runtime.execution.sandbox.plugins.local.support.paths import LocalSandboxPaths

_MACOS_DEVELOPER_READ_ROOTS = (
    "/Library/Developer/CommandLineTools",
    "/Applications/Xcode.app/Contents/Developer",
    "/Applications/Xcode-beta.app/Contents/Developer",
)


def _macos_developer_read_roots(
    *,
    environ=None,
    selected_link: Path = Path("/var/db/xcode_select_link"),
) -> tuple[str, ...]:
    """Developer trees that /usr/bin/python3 must read through libxcselect."""
    roots: list[str] = list(_MACOS_DEVELOPER_READ_ROOTS)
    extra = (os.environ if environ is None else environ).get("DEVELOPER_DIR")
    if extra:
        roots.append(str(extra))
    try:
        if selected_link.exists() or selected_link.is_symlink():
            roots.append(str(selected_link.resolve()))
    except OSError:
        pass
    seen: set[str] = set()
    unique: list[str] = []
    for path in roots:
        # Xcode's command shims load frameworks and resources beside Developer
        # (for example Contents/SharedFrameworks), not only inside that tree.
        developer = Path(path)
        if developer.name == "Developer" and developer.parent.name == "Contents":
            path = str(developer.parent)
        if path and path not in seen:
            seen.add(path)
            unique.append(path)
    return tuple(unique)


# Keep the trampoline in memory. Executing a helper file from a workspace
# checkout would let a prior command rewrite code that runs BEFORE isolation.
_LAUNCH_CODE = """
import os, resource, sys
cgroup, file_limit, uid, gid, *argv = sys.argv[1:]
if cgroup != '-':
    with open(os.path.join(cgroup, 'cgroup.procs'), 'w') as stream:
        stream.write(str(os.getpid()))
if os.geteuid() == 0:
    if int(uid) == 0 or int(gid) == 0:
        raise PermissionError('sandbox payload cannot run as host root')
    os.setgroups([])
    os.setgid(int(gid))
    os.setuid(int(uid))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
if int(file_limit):
    resource.setrlimit(resource.RLIMIT_FSIZE, (int(file_limit), int(file_limit)))
os.execv(argv[0], argv)
"""


def _write_checked(path: Path, value: str) -> None:
    path.write_text(value)
    if path.read_text().strip() != value:
        raise RuntimeError(f"kernel did not accept {path.name}={value}")


def _trusted_utility(name: str, workspace: Path) -> str:
    candidate = shutil.which(name)
    if candidate is None:
        raise RuntimeError(f"{name} is required")
    resolved = Path(candidate).resolve(strict=True)
    if resolved == workspace or workspace in resolved.parents:
        raise PermissionError(
            f"{name} must be installed outside the writable workspace"
        )
    return str(resolved)


def _seccomp_filter(
    *, network_enabled: bool = False, proxy_bridge: bool = False
) -> int:
    """Deny alternate networking, host IPC and namespace/kernel control paths."""
    library = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    library.seccomp_init.argtypes = [ctypes.c_uint32]
    library.seccomp_init.restype = ctypes.c_void_p
    library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    library.seccomp_syscall_resolve_name.restype = ctypes.c_int
    library.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    library.seccomp_rule_add.restype = ctypes.c_int
    library.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
    library.seccomp_export_bpf.restype = ctypes.c_int
    library.seccomp_release.argtypes = [ctypes.c_void_p]

    class Argument(ctypes.Structure):
        _fields_ = [
            ("arg", ctypes.c_uint),
            ("op", ctypes.c_int),
            ("a", ctypes.c_uint64),
            ("b", ctypes.c_uint64),
        ]

    library.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(Argument),
    ]
    library.seccomp_rule_add_array.restype = ctypes.c_int
    context = library.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("cannot initialize seccomp filter")
    fd = None
    try:
        for name in (
            *(() if network_enabled else ("socket", "connect")),
            *(() if proxy_bridge else ("bind", "listen", "accept", "accept4")),
            "ptrace",
            "process_vm_readv",
            "process_vm_writev",
            "pidfd_getfd",
            "bpf",
            "perf_event_open",
            "keyctl",
            "add_key",
            "request_key",
            "userfaultfd",
            "open_by_handle_at",
            "mount",
            "umount2",
            "unshare",
            "setns",
            "fsopen",
            "fsmount",
            "move_mount",
            "open_tree",
            "mount_setattr",
            "io_uring_setup",
            "quotactl",
            "quotactl_fd",
        ):
            number = library.seccomp_syscall_resolve_name(name.encode())
            if number < 0:
                if name in {"socket", "connect", "bind"}:
                    raise RuntimeError(
                        f"seccomp cannot resolve required syscall {name}"
                    )
                continue
            if library.seccomp_rule_add(context, 0x00050001, number, 0) != 0:  # EPERM
                raise RuntimeError(f"cannot deny syscall {name}")
        if network_enabled:
            # Outbound IP sockets only. Keep host Unix sockets, netlink,
            # raw packet families and future address families inaccessible.
            socket_call = library.seccomp_syscall_resolve_name(b"socket")
            if socket_call < 0:
                raise RuntimeError("seccomp cannot resolve socket")
            for family in range(46):
                if family in (
                    {1, 2, 10} if proxy_bridge else {2, 10}
                ):  # Unix bridge / IP
                    continue
                argument = Argument(0, 7, 0xFFFFFFFF, family)  # MASKED_EQ
                if (
                    library.seccomp_rule_add_array(
                        context, 0x00050001, socket_call, 1, ctypes.byref(argument)
                    )
                    != 0
                ):
                    raise RuntimeError("cannot restrict socket address family")
            argument = Argument(0, 5, 46, 0)  # GE, also rejects high-bit aliases
            if (
                library.seccomp_rule_add_array(
                    context, 0x00050001, socket_call, 1, ctypes.byref(argument)
                )
                != 0
            ):
                raise RuntimeError("cannot deny unknown socket address families")
        # Directory owners can clear PROJINHERIT without changing their project
        # ID. Block both XFS fsxattr and legacy flag setters, or new files could
        # fall back to project 0 and escape quota accounting.
        ioctl = library.seccomp_syscall_resolve_name(b"ioctl")
        if ioctl < 0:
            raise RuntimeError("seccomp cannot resolve ioctl")
        for command in (0x401C5820, 0x40086602, 0x40046602):
            # ioctl's request is truncated to 32 bits by the kernel. Mask high
            # bits too, otherwise a 64-bit alias could bypass an equality rule.
            argument = Argument(1, 7, 0xFFFFFFFF, command)  # SCMP_CMP_MASKED_EQ
            if (
                library.seccomp_rule_add_array(
                    context, 0x00050001, ioctl, 1, ctypes.byref(argument)
                )
                != 0
            ):
                raise RuntimeError("cannot protect XFS project inheritance")
        fd = getattr(os, "memfd_create")("sage-seccomp", getattr(os, "MFD_CLOEXEC"))
        if library.seccomp_export_bpf(context, fd) != 0:
            raise RuntimeError("cannot export seccomp filter")
        os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    finally:
        library.seccomp_release(context)


class _XfsQuota(ctypes.Structure):
    # linux/dqblk_xfs.h, fs_disk_quota_t; block limits use 512-byte units.
    _fields_ = [
        ("version", ctypes.c_int8),
        ("flags", ctypes.c_int8),
        ("fieldmask", ctypes.c_uint16),
        ("id", ctypes.c_uint32),
        ("blk_hardlimit", ctypes.c_uint64),
        ("blk_softlimit", ctypes.c_uint64),
        ("ino_hardlimit", ctypes.c_uint64),
        ("ino_softlimit", ctypes.c_uint64),
        ("bcount", ctypes.c_uint64),
        ("icount", ctypes.c_uint64),
        ("rest", ctypes.c_byte * 56),
    ]


def check_project_quota(root: Path, mount: Path, limit_bytes: int) -> int:
    """Read back enforced quota and project inheritance, not config claims."""
    import fcntl
    import subprocess

    if root == mount or mount not in root.parents:
        raise ValueError("workspace must be a subdirectory of linux_quota_mount")
    if root.stat().st_dev != mount.stat().st_dev:
        raise ValueError("workspace is not on the quota filesystem")
    utility = _trusted_utility("xfs_quota", root)
    result = subprocess.run(
        [utility, "-x", "-c", "state -p", str(mount)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env={"LC_ALL": "C"},
    )
    if "Accounting: ON" not in result.stdout or "Enforcement: ON" not in result.stdout:
        raise RuntimeError("XFS project quota accounting and enforcement must be ON")

    def attributes(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            # FS_IOC_FSGETXATTR = _IOR('X', 31, struct fsxattr[28]).
            data = fcntl.ioctl(fd, 0x801C581F, bytes(28))
            flags, _, _, project_id = struct.unpack_from("=4I", data)
            return flags, project_id
        finally:
            os.close(fd)

    flags, project_id = attributes(root)
    if not project_id or not flags & 0x200:
        raise RuntimeError("workspace needs a nonzero XFS project with PROJINHERIT")
    # Reject pre-existing ways around accounting before admitting any command.
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            path = Path(directory) / name
            if path.is_symlink():
                raise PermissionError("quota workspace cannot contain symlinks")
            stat = path.stat()
            if stat.st_dev != root.stat().st_dev:
                raise PermissionError("nested mounts are forbidden in quota workspace")
            flags, child_id = attributes(path)
            if child_id != project_id or (path.is_dir() and not flags & 0x200):
                raise RuntimeError("workspace descendants must inherit the XFS project")
            if path.is_file() and stat.st_nlink > 1:
                raise PermissionError("hard links are forbidden in quota workspace")
    libc = ctypes.CDLL(None, use_errno=True)
    quota = _XfsQuota()
    fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY)
    try:
        query = getattr(libc, "quotactl_fd", None)
        if query is None:
            raise RuntimeError("quotactl_fd requires a recent Linux libc/kernel")
        if query(fd, 0x580302, project_id, ctypes.byref(quota)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    finally:
        os.close(fd)
    if not quota.blk_hardlimit or quota.blk_hardlimit * 512 > limit_bytes:
        raise RuntimeError(
            "XFS project hard quota exceeds resources.disk_mb; ask the host administrator to lower it"
        )
    if not quota.ino_hardlimit or quota.ino_hardlimit > limit_bytes // 4096:
        raise RuntimeError(
            "XFS project needs an inode hard quota no greater than disk bytes / 4096"
        )
    return project_id


class LocalResourceBoundary:
    def __init__(
        self,
        row,
        *,
        cgroup_root=None,
        quota_mount=None,
        execution_uid=None,
        execution_gid=None,
        extra_read_paths=(),
        isolation_python=None,
    ):
        self.row = row
        self.host_python = Path(isolation_python or sys.executable).resolve(strict=True)
        self.cgroup_root = Path(cgroup_root) if cgroup_root else None
        self.quota_mount = Path(quota_mount) if quota_mount else None
        self.cgroup = None
        self.execution_uid = os.geteuid() if execution_uid is None else execution_uid
        self.execution_gid = os.getegid() if execution_gid is None else execution_gid
        self.extra_read_paths = tuple(extra_read_paths)
        self.network_broker: ShellNetworkBroker | None = None
        self.jobs: dict[int, Path] = {}
        self._monitors: dict[int, asyncio.Task] = {}
        self._tracked = {}
        self._root_processes = {}
        self._descendants_by_root = {}
        self.paths = LocalSandboxPaths(row.root, getattr(getattr(row, "spec", None), "workspace_root", "/workspace"), sys.platform)
        self.scratch = self.paths.temporary

    def _host_read_paths(self) -> tuple[str, ...]:
        workspace = self.row.root.resolve()
        extras: list[str] = []
        seen: set[str] = set()
        for raw in self.extra_read_paths:
            try:
                resolved = Path(raw).expanduser().resolve()
            except OSError:
                continue
            if (
                not resolved.is_dir()
                or resolved == Path("/")
                or resolved == workspace
                or workspace in resolved.parents
            ):
                continue
            path = str(resolved)
            if path in seen:
                continue
            seen.add(path)
            extras.append(path)
        return tuple(extras)

    async def prepare(self):
        from sagents.v2.runtime.execution.sandbox.plugins.local.support.interpreter import inspect_isolation_python

        interpreter = await asyncio.to_thread(
            inspect_isolation_python, str(self.host_python), forbidden_roots=(self.row.root,),
        )
        self.extra_read_paths = tuple(dict.fromkeys((
            *self.extra_read_paths, *interpreter["paths"], str(self.host_python.parent),
        )))
        for trusted_path in (self.host_python, __file__, os.__file__):
            # Frozen modules need not exist as loose .py files. Only the
            # separately probed isolation interpreter must be a real file.
            resolved = Path(trusted_path).resolve()
            if resolved == self.row.root or self.row.root in resolved.parents:
                raise PermissionError(
                    "host sandbox runtime must be installed outside the writable workspace"
                )
        validate_shell_network(self.row.spec.network)
        if self.row.spec.mounts:
            raise ValueError("native local isolation does not allow extra mounts")
        if (
            self.row.spec.process.enabled
            and self.row.spec.filesystem.allowed_operations
            not in {
                frozenset(FileOperation),
                frozenset({FileOperation.READ, FileOperation.LIST}),
            }
        ):
            raise ValueError(
                "native processes require full workspace operations or read/list only; partial write policies cannot be enforced"
            )
        if self.row.spec.process.enabled and self.row.spec.filesystem.allowed_roots != (
            self.row.spec.workspace_root,
        ):
            raise ValueError(
                "process isolation requires the entire workspace as its allowed root"
            )
        if sys.platform == "linux":
            import subprocess

            bwrap = _trusted_utility("bwrap", self.row.root)
            help_result = await asyncio.to_thread(
                subprocess.run,
                [bwrap, "--help"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
                env={"PATH": os.defpath, "LANG": "C"},
            )
            if any(
                flag not in help_result.stdout
                for flag in (
                    "--bind-fd",
                    "--ro-bind-fd",
                    "--disable-userns",
                    "--seccomp",
                )
            ):
                raise RuntimeError(
                    "bubblewrap must support checked FD mounts, disabling user namespaces and seccomp"
                )
            probe_fd = _seccomp_filter()
            os.close(probe_fd)
            virtual_root = Path(self.row.spec.workspace_root)
            if (
                not virtual_root.is_absolute()
                or ".." in virtual_root.parts
                or str(virtual_root) == "/"
                or virtual_root.parts[1]
                in {
                    "usr",
                    "bin",
                    "sbin",
                    "lib",
                    "lib64",
                    "dev",
                    "proc",
                    "sys",
                    "tmp",
                }
            ):
                raise ValueError(
                    "workspace_root overlaps the Linux runtime or is not canonical"
                )
            for alias in (Path("/home/agent"), Path("/var/tmp")):
                if virtual_root == alias or virtual_root in alias.parents or alias in virtual_root.parents:
                    raise ValueError(f"workspace_root overlaps sandbox runtime directory {alias}")
            if not shutil.which("bwrap"):
                raise RuntimeError("Linux local sandbox requires bwrap")
            # Quotas are the hard-limit half of this boundary, and they are the
            # half an administrator has to prepare: a delegated cgroup subtree
            # and an XFS project mount. Without them the kernel cannot cap CPU,
            # memory or disk, so a spec that asks for hard limits is refused
            # here exactly as native macOS refuses it. The isolation half is not
            # negotiable either way — bubblewrap still unshares every namespace,
            # drops capabilities and applies the seccomp filter below, so an
            # unconfigured host runs contained work without quotas rather than
            # an ordinary host subprocess.
            metered = bool(self.cgroup_root and self.quota_mount)
            if self.row.spec.resources.require_hard_limits and not metered:
                raise RuntimeError(
                    "Linux hard limits require linux_cgroup_root and linux_quota_mount"
                )
            # A root host process must use a dedicated unprivileged worker.
            if self.execution_uid == 0 or self.execution_gid == 0:
                raise PermissionError(
                    "configure non-root linux_execution_uid and linux_execution_gid"
                )
            if self.row.root.stat().st_uid != self.execution_uid:
                raise PermissionError(
                    "workspace must belong to the sandbox execution user"
                )
            if metered:
                assert self.quota_mount is not None and self.cgroup_root is not None
                await asyncio.to_thread(
                    check_project_quota,
                    self.row.root,
                    self.quota_mount.resolve(strict=True),
                    self.row.spec.resources.disk_mb * 1024**2,
                )
                controllers = (
                    (self.cgroup_root / "cgroup.subtree_control").read_text().split()
                )
                if not {"cpu", "memory", "pids"}.issubset(controllers):
                    raise RuntimeError(
                        "delegate cpu, memory and pids controllers before provisioning"
                    )
                self.cgroup = self.cgroup_root / self.row.ref.sandbox_id
                self.cgroup.mkdir()
                try:
                    limits = self.row.spec.resources
                    _write_checked(
                        self.cgroup / "cpu.max",
                        f"{int(limits.cpu_percent * 1000)} 100000",
                    )
                    _write_checked(
                        self.cgroup / "memory.max", str(limits.memory_mb * 1024**2)
                    )
                    _write_checked(self.cgroup / "memory.swap.max", "0")
                    _write_checked(self.cgroup / "memory.oom.group", "1")
                    _write_checked(self.cgroup / "pids.max", str(limits.max_processes))
                    if not (self.cgroup / "cgroup.kill").exists():
                        raise RuntimeError(
                            "cgroup.kill support is required (Linux 5.14+)"
                        )
                    (self.cgroup / "cgroup.subtree_control").write_text(
                        "+cpu +memory +pids"
                    )
                except BaseException:
                    self.cgroup.rmdir()
                    self.cgroup = None
                    raise
            else:
                import psutil

                # Without a cgroup the supervisor samples the process tree, so
                # verify that dependency before admitting work, as macOS does.
                psutil.Process()
        elif sys.platform == "darwin":
            if self.row.spec.resources.require_hard_limits:
                raise RuntimeError(
                    "native macOS cannot enforce aggregate CPU/memory/disk hard limits"
                )
            if not Path("/usr/bin/sandbox-exec").exists():
                raise RuntimeError("Seatbelt sandbox-exec is unavailable")
            import psutil

            psutil.Process()  # Verify the monitor dependency before admitting work.
        else:
            raise RuntimeError("native local sandbox supports Linux and macOS only")
        for directory in self.paths.directories:
            if directory.is_symlink():
                raise PermissionError(f"sandbox runtime directory cannot be a symlink: {directory}")
            directory.mkdir(mode=0o700, exist_ok=True)
            if os.geteuid() == 0:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fchown(fd, self.execution_uid, self.execution_gid)
                finally:
                    os.close(fd)
        # Check link counts in the same descriptor-relative walk as the quota.
        used_bytes = await bounded_to_thread(
            "workspace-usage", lambda: self.disk_bytes(reject_hardlinks=sys.platform == "darwin")
        )
        limit_mb = self.row.spec.resources.disk_mb
        if used_bytes > limit_mb * 1024**2:
            raise SageV2Error(RuntimeErrorInfo(
                code="sandbox.workspace_quota_exceeded",
                category=ErrorCategory.RESOURCE_LOST,
                message="existing workspace exceeds resources.disk_mb",
                message_key="error.sandbox.workspace_quota_exceeded",
                message_params={"used_mb": (used_bytes + 1024**2 - 1) // 1024**2, "limit_mb": limit_mb},
                safe_to_resume=True,
                metadata={
                    "side_effect_state": "not_applied", "used_bytes": used_bytes,
                    "limit_bytes": limit_mb * 1024**2,
                    "recovery_action": "increase_quota_or_archive_working_files",
                },
            ))
        if self.row.spec.network.mode in {NetworkMode.PUBLIC_ONLY, NetworkMode.ALLOWLIST, NetworkMode.PROXY}:
            if self.row.spec.network.mode == NetworkMode.PUBLIC_ONLY:
                from .network import _excluded_networks
                await asyncio.to_thread(_excluded_networks)
            broker = ShellNetworkBroker(self.row.spec.network, run_id=self.row.ref.owner_run_id)
            try:
                await broker.start(
                    unix=sys.platform == "linux",
                    uid=self.execution_uid,
                    gid=self.execution_gid,
                )
            except BaseException:
                await broker.close()
                raise
            self.network_broker = broker

    async def verify_public_egress(self):
        """Exercise the actual launch path before accepting an isolated sandbox."""
        import subprocess

        if self.network_broker is None:
            raise RuntimeError("missing HTTP egress broker")
        probe = "import os, socket, sys; assert os.environ['HTTPS_PROXY']"
        if sys.platform == "linux":
            probe += """
assert os.readlink('/proc/self/ns/net') != sys.argv[1]
try:
    socket.socket(socket.AF_UNIX)
except PermissionError:
    pass
else:
    sys.exit('missing socket filter')
"""
        namespace = os.readlink("/proc/self/ns/net") if sys.platform == "linux" else "-"
        env = {"PATH": os.defpath}
        command, job, fds = self.command(
            str(self.host_python), ["-IS", "-c", probe, namespace], self.row.root, env,
        )
        try:
            result = await asyncio.to_thread(
                subprocess.run, command, pass_fds=tuple(fds), env=env, cwd=self.row.root,
                capture_output=True, timeout=10, start_new_session=True,
            )
            if result.returncode:
                raise RuntimeError("isolated network launcher probe failed")
        finally:
            for fd in fds:
                os.close(fd)
            if job is not None:
                await self.finish_job(job)

    def command(self, executable, argv, cwd, env):
        spec = self.row.spec
        if spec.network.mode == NetworkMode.PUBLIC_ONLY:
            if self.network_broker is None:
                raise RuntimeError("public_only requires an isolated egress broker")
            env.pop("npm_config_offline", None)
        file_limit = min(
            spec.filesystem.max_file_bytes or spec.resources.disk_mb * 1024**2,
            spec.resources.disk_mb * 1024**2,
        )
        job = None
        launch_fds = []
        if sys.platform == "linux":
            from sagents.v2.contracts.common import new_id

            bwrap = _trusted_utility("bwrap", self.row.root)
            # One cgroup per command, under the sandbox's own. A host without a
            # delegated subtree has no cgroup to put the command in; the
            # launcher already knows how to start one unmetered, because that
            # is how every macOS command starts.
            if self.cgroup is not None:
                job = self.cgroup / new_id("job")
                job.mkdir()
            try:
                launch_fds = [
                    os.open(self.row.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                ]
                launch_fds.append(
                    os.open(self.scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                )
                launch_fds.append(
                    _seccomp_filter(
                        network_enabled=spec.network.mode not in {NetworkMode.NONE, NetworkMode.HTTP_REQUESTS},
                        proxy_bridge=self.network_broker is not None,
                    )
                )
                # Each --bind-fd consumes and closes its descriptor. Use a
                # distinct duplicate for the second scratch mount.
                launch_fds.append(os.dup(launch_fds[1]))
                launch_fds.append(os.open(self.paths.home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
            except BaseException:
                for fd in launch_fds:
                    os.close(fd)
                if job is not None:
                    job.rmdir()
                raise
            root_source, scratch_source = [str(fd) for fd in launch_fds[:2]]
            writable = (
                bool(
                    spec.filesystem.allowed_operations
                    & {
                        FileOperation.WRITE,
                        FileOperation.CREATE,
                        FileOperation.DELETE,
                    }
                )
                and not spec.process.read_only
            )
            command = [
                bwrap,
                "--unshare-all",
                # --unshare-all only sets --unshare-user-try. bubblewrap rejects
                # --disable-userns unless --unshare-user itself is present; the
                # later non-root DWIM that implies a user namespace runs too late.
                "--unshare-user",
                "--disable-userns",
                "--die-with-parent",
                "--new-session",
                "--cap-drop",
                "ALL",
                "--clearenv",
                "--seccomp",
                str(launch_fds[2]),
            ]
            if spec.network.mode == NetworkMode.UNRESTRICTED:
                command += ["--share-net"]
            if self.network_broker is not None:
                command += [
                    "--ro-bind",
                    str(self.network_broker.socket_path),
                    "/sage-egress.sock",
                ]
            if spec.network.mode not in {NetworkMode.NONE, NetworkMode.HTTP_REQUESTS}:
                for path in (
                    "/etc/resolv.conf",
                    "/etc/hosts",
                    "/etc/nsswitch.conf",
                    "/etc/ssl",
                    "/etc/pki",
                    "/etc/gai.conf",
                ):
                    if Path(path).exists():
                        command += ["--ro-bind", path, path]
            for path in (
                "/usr/bin",
                "/usr/sbin",
                "/usr/lib",
                "/usr/lib64",
                "/usr/libexec",
                "/usr/share",
                "/usr/local/bin",
                "/usr/local/lib",
                "/bin",
                "/sbin",
                "/lib",
                "/lib64",
                *self._host_read_paths(),
            ):
                if Path(path).exists():
                    command += ["--ro-bind", path, path]
            command += [
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                # Child stdio="ignore", git and shells open /dev/null O_RDWR.
                # A normal --bind adds nodev and makes opening this device fail
                # with EACCES. Bind only this device; --remount-ro below is not
                # recursive, so it stays writable under the read-only /dev.
                "--dev-bind",
                "/dev/null",
                "/dev/null",
                "--bind-fd" if writable else "--ro-bind-fd",
                root_source,
                spec.workspace_root,
                "--bind-fd",
                scratch_source,
                "/tmp",
                "--bind-fd",
                str(launch_fds[3]),
                "/dev/shm",
                "--bind-fd" if writable else "--ro-bind-fd",
                str(launch_fds[4]),
                "/home/agent",
                "--symlink",
                "/tmp",
                "/var/tmp",
                "--chdir",
                self.paths.wire_path(cwd),
            ]
            payload_env = {**env, **self.paths.environment}
            if self.network_broker is None:
                for key, value in payload_env.items():
                    command += ["--setenv", key, value]
                payload = [executable, *argv]
            else:
                # Never inject payload loader/Python environment into the
                # trusted bridge interpreter. Apply it only at payload exec.
                filter_fd = _seccomp_filter(network_enabled=True)
                try:
                    filter_bytes = os.read(filter_fd, 1024 * 1024)
                finally:
                    os.close(filter_fd)
                payload = [
                    str(self.host_python),
                    "-I",
                    "-c",
                    LINUX_PROXY_LAUNCH,
                    "/sage-egress.sock",
                    self.network_broker.token,
                    base64.b64encode(filter_bytes).decode("ascii"),
                    json.dumps(payload_env),
                    executable,
                    *argv,
                ]
            command += [
                "--remount-ro",
                "/proc",
                "--remount-ro",
                "/dev",
                "--remount-ro",
                "/",
                "--",
                *payload,
            ]
        else:

            def quote(value):
                return json.dumps(str(value), ensure_ascii=False)

            reads = [
                "/System/Library",
                # Apple-installed frameworks can be symlinked here from
                # /System/Library (e.g. Xcode's MobileDevice dependency).
                "/Library/Apple/System/Library",
                "/usr/bin",
                "/usr/sbin",
                "/usr/lib",
                "/usr/libexec",
                "/usr/share",
                "/usr/local/bin",
                "/usr/local/lib",
                "/bin",
                "/sbin",
                "/Library/Frameworks",
                *_macos_developer_read_roots(),
                *self._host_read_paths(),
                "/opt/homebrew/bin",
                "/opt/homebrew/lib",
                "/opt/homebrew/libexec",
                "/opt/homebrew/share",
                "/opt/homebrew/Cellar",
                "/opt/homebrew/Frameworks",
                str(self.row.root),
            ]
            profile = [
                "(version 1)",
                "(deny default)",
                "(allow process*)",
                "(allow sysctl-read)",
                "(allow file-read-metadata)",
                '(allow file-read* (literal "/"))',
                "(allow file-read* "
                + " ".join(f"(subpath {quote(p)})" for p in reads)
                + ")",
                '(allow file-read* (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random") (literal "/var/db/xcode_select_link"))',
                # xcodebuild checks the host's accepted license before the
                # system Python shim can resolve its interpreter.
                '(allow file-read* (literal "/Library/Preferences/com.apple.dt.Xcode.plist"))',
                '(allow file-write* (literal "/dev/null"))',
            ]
            if spec.metadata.get("allow_metal") is True:
                # Blender's glog startup can dereference a missing account name
                # when USER is unset and directory service lookup is denied.
                env.setdefault("USER", "agent")
                # Background Blender probes Metal during startup.
                profile.append(
                    '(allow iokit-open-user-client (iokit-user-client-class "AGXDeviceUserClient"))'
                )
            if spec.network.mode == NetworkMode.UNRESTRICTED:
                profile += [
                    '(allow network-outbound (remote ip "*:*"))',
                    # macOS resolves names through system DNS services.
                    '(allow network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))',
                    '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo") (global-name "com.apple.mDNSResponder"))',
                    '(allow file-read* (literal "/private/etc/hosts") (literal "/private/etc/resolv.conf"))',
                    '(allow file-read* (subpath "/private/etc/ssl") (subpath "/opt/homebrew/etc/openssl@3") (subpath "/opt/homebrew/etc/ca-certificates") (subpath "/usr/local/etc/openssl@3") (subpath "/usr/local/etc/ca-certificates"))',
                    '(allow mach-lookup (global-name "com.apple.trustd.agent") (global-name "com.apple.trustd"))',
                ]
            if self.network_broker is not None:
                profile += [
                    f'(allow network-outbound (remote tcp "localhost:{self.network_broker.port}"))',
                    '(allow file-read* (subpath "/private/etc/ssl") (subpath "/opt/homebrew/etc/openssl@3") (subpath "/opt/homebrew/etc/ca-certificates") (subpath "/usr/local/etc/openssl@3") (subpath "/usr/local/etc/ca-certificates"))',
                ]
                env.update(self.network_broker.environment())
            if not spec.process.read_only and spec.filesystem.allowed_operations & {
                FileOperation.WRITE,
                FileOperation.CREATE,
                FileOperation.DELETE,
            }:
                profile += [f"(allow file-write* (subpath {quote(self.row.root)}))"]
            env.update(self.paths.environment)
            command = [
                "/usr/bin/sandbox-exec",
                "-p",
                "\n".join(profile),
                "/usr/bin/env",
                "-i",
                *[f"{key}={value}" for key, value in env.items()],
                executable,
                *argv,
            ]
        # Loader variables must take effect only AFTER the isolation boundary.
        env.clear()
        env.update({"PATH": os.defpath, "LANG": "C"})
        return (
            [
                str(self.host_python),
                # The pre-isolation launcher only needs the standard library.
                # Skip site initialization and installed package startup hooks.
                "-IS",
                "-c",
                _LAUNCH_CODE,
                str(job) if job else "-",
                str(file_limit),
                str(self.execution_uid),
                str(self.execution_gid),
                *command,
            ],
            job,
            launch_fds,
        )

    def started(self, process, job):
        if job is not None:
            self.jobs[process.pid] = job
        else:
            import psutil

            try:
                self._root_processes[process.pid] = psutil.Process(process.pid)
            except psutil.NoSuchProcess:
                return
            if not self._monitors:
                self._monitors[0] = asyncio.create_task(self._monitor())

    async def _monitor(self):
        import psutil

        last = time.monotonic()
        cpu_previous = {}
        try:
            while self._root_processes:
                for root in list(self._root_processes.values()):
                    try:
                        for process in [root, *root.children(recursive=True)]:
                            key = (process.pid, process.create_time())
                            self._tracked[key] = process
                            self._descendants_by_root.setdefault(root.pid, set()).add(key)
                    except psutil.NoSuchProcess:
                        pass
                rss, cpu_delta = 0, 0.0
                for key, process in list(self._tracked.items()):
                    try:
                        usage = process.cpu_times()
                        total = usage.user + usage.system
                        cpu_delta += max(0, total - cpu_previous.get(key, total))
                        cpu_previous[key] = total
                        rss += process.memory_info().rss
                    except psutil.NoSuchProcess:
                        self._tracked.pop(key, None)
                limits = self.row.spec.resources
                used = await self.row.accounting.monitor_usage(self.measure_disk_bytes)
                if (
                    rss > limits.memory_mb * 1024**2
                    or used > limits.disk_mb * 1024**2
                    or len(self._tracked) > limits.max_processes
                ):
                    self._mark_lost(
                        "sandbox resource limit exceeded",
                        reason="resource_limit_exceeded",
                        memory_bytes=rss, memory_limit_bytes=limits.memory_mb * 1024**2,
                        disk_bytes=used, disk_limit_bytes=limits.disk_mb * 1024**2,
                        process_count=len(self._tracked), process_limit=limits.max_processes,
                    )
                    for process in list(self._tracked.values()):
                        try:
                            process.kill()
                        except psutil.NoSuchProcess:
                            pass
                    return
                elapsed = time.monotonic() - last
                delay = max(0, cpu_delta / (limits.cpu_percent / 100) - elapsed)
                paused = []
                try:
                    if delay:
                        for process in list(self._tracked.values()):
                            try:
                                process.suspend()
                                paused.append(process)
                            except psutil.NoSuchProcess:
                                pass
                        await asyncio.sleep(delay)
                finally:
                    for process in paused:
                        try:
                            process.resume()
                        except psutil.NoSuchProcess:
                            pass
                last = time.monotonic()
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Losing the monitor cannot silently turn into unmonitored execution.
            self._mark_lost(
                f"sandbox resource monitor failed: {type(exc).__name__}: {exc}",
                reason="resource_monitor_failed",
            )
            for process in list(self._tracked.values()):
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    pass
            raise

    def _mark_lost(self, message, **metadata):
        self.row.state = type(self.row.state).LOST
        # Preserve the first cause; cleanup must not hide the original failure.
        if getattr(self.row, "failure", None) is None:
            self.row.failure = RuntimeErrorInfo(
                code="sandbox.lost",
                category=ErrorCategory.RESOURCE_LOST,
                message=(f"{message}; diagnostics={metadata}"),
                safe_to_resume=True,
                metadata={"sandbox_id": self.row.ref.sandbox_id,
                          "state": self.row.state.value, **metadata},
            )

    def check_recovery(self):
        """Probe existing enforcement without weakening limits or replaying work."""
        if not self.row.root.is_dir():
            raise FileNotFoundError(f"workspace directory missing: {self.row.root}")
        if self._root_processes or self.jobs or self._tracked:
            raise RuntimeError("previous sandbox processes have not been fully reaped")
        if self.cgroup:
            if not (self.cgroup / "cgroup.kill").exists():
                raise RuntimeError(f"cgroup enforcement is missing: {self.cgroup}")
        else:
            import psutil
            probe = psutil.Process()
            probe.children(recursive=True)
            probe.memory_info()
            probe.cpu_times()
        used = self.disk_bytes(reject_hardlinks=True)
        limit = self.row.spec.resources.disk_mb * 1024**2
        if used > limit:
            raise RuntimeError(f"workspace disk usage {used} exceeds limit {limit} bytes")

    def disk_bytes(self, *, exclude=None, reject_hardlinks=False):
        return workspace_usage(
            self.row.root, exclude=exclude, reject_hardlinks=reject_hardlinks,
        )[1]

    async def measure_disk_bytes(self, *, exclude=None):
        measure = self.disk_bytes if exclude is None else lambda: self.disk_bytes(exclude=exclude)
        return await bounded_to_thread("workspace-usage", measure)

    async def _record_finished_disk_usage(self):
        used = await self.measure_disk_bytes()
        if used > self.row.spec.resources.disk_mb * 1024**2:
            self._mark_lost(
                "sandbox exceeded resources.disk_mb", reason="disk_limit_exceeded",
                disk_bytes=used,
                disk_limit_bytes=self.row.spec.resources.disk_mb * 1024**2,
            )

    async def finish(self, process):
        job = self.jobs.pop(process.pid, None)
        if job:
            await self.finish_job(job)
        self._root_processes.pop(process.pid, None)
        # A completed member must not leave descendants running while siblings
        # keep the shared supervisor alive. Only reap this command's tree.
        if self.cgroup is None:
            import psutil
            for key in self._descendants_by_root.pop(process.pid, set()):
                tracked = self._tracked.pop(key, None)
                if tracked is not None:
                    try:
                        tracked.kill()
                    except psutil.NoSuchProcess:
                        pass
        if not self._root_processes and self._monitors:
            for task in self._monitors.values():
                task.cancel()
            await asyncio.gather(*self._monitors.values(), return_exceptions=True)
            self._monitors.clear()
            import psutil

            for tracked in list(self._tracked.values()):
                try:
                    tracked.kill()
                except psutil.NoSuchProcess:
                    pass
            self._tracked.clear()
            self._descendants_by_root.clear()
        await settle_operation(self._record_finished_disk_usage())
        if getattr(self.row, "failure", None) is not None:
            # Processes may already have written files: do not claim not_applied.
            available = self.row.root.is_dir()
            failure = self.row.failure
            raise SageV2Error(failure.model_copy(update={
                "safe_to_resume": available,
                "message": (f"{failure.message}; command has been stopped and reaped; "
                            "files may have changed: inspect them before trying a revised command; "
                            f"workspace_available={available}"),
                "metadata": {**failure.metadata, "process_settled": True,
                             "side_effect_state": "may_have_applied", "do_not_replay": True,
                             "available_capabilities": ["filesystem"] if available else []},
            }))

    async def finish_job(self, job):
        (job / "cgroup.kill").write_text("1")
        for _ in range(100):
            if "populated 0" in (job / "cgroup.events").read_text():
                job.rmdir()
                return
            await asyncio.sleep(0.02)
        raise RuntimeError("sandbox cgroup still contains descendants")

    def kill_job(self, pid):
        job = self.jobs.get(pid)
        if job is not None:
            (job / "cgroup.kill").write_text("1")

    async def terminate(self):
        if self.network_broker:
            await self.network_broker.close()
        if self.cgroup:
            (self.cgroup / "cgroup.kill").write_text("1")

    def remove(self):
        if self.cgroup and self.cgroup.exists():
            self.cgroup.rmdir()
