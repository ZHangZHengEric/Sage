"""Run in a disposable Sage Server Linux image with the normal sandbox flags."""
import asyncio
import os
import tempfile
from pathlib import Path

from app.v2.server.runtime.sdk_plugins import SERVER_PROCESS_DEFAULTS
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.runtime.execution.sandbox import (
    FileOperation, FileSystemPolicy, LocalWorkspaceSandboxProvider, NetworkPolicy,
    OperationIntent, ProcessPolicy, ProcessRequest, ResolvedSandboxSpec, ResourceLimits,
    SandboxGrantIssuer,
)

SCRIPT = r"""
set -eu
test "$(id -u)" != 0
test "$(readlink /proc/self/ns/net)" != "$1"
python3 skills/sample/scripts/check.py
echo 'isolated child and private destinations OK'
curl -fsSL --max-time 20 https://pypi.org/simple/idna/ -o packages.html
test -s packages.html
echo 'HTTPS OK'
python3 -m pip install -q --disable-pip-version-check --no-cache-dir --no-deps --retries 1 --target deps idna==3.10
test -f deps/idna/__init__.py
echo 'pip OK'
npm install --ignore-scripts --no-audit --no-fund --fetch-retries=1 is-number@7.0.0
node -e "if (!require('is-number')(3)) process.exit(1)"
echo 'npm OK'
curl -fsSL --max-time 20 https://api.github.com/repos/git/git -o repo.json
python3 -c "import json; assert json.load(open('repo.json'))['full_name']=='git/git'"
echo 'GitHub API OK'
"""
CHECK = """
import os, socket, subprocess
for host in ('127.0.0.1', '10.0.0.1', '172.17.0.1', '192.168.1.1', '169.254.169.254',
             '100.100.100.200', '[::1]', '[fd00::1]', '[64:ff9b::a00:1]', '[::ffff:127.0.0.1]'):
    p = subprocess.run(['curl','--max-time','3','-si','http://'+host+'/'],capture_output=True)
    assert b'403 sandbox.network_access_denied' in p.stdout, host
os.environ.clear()
try:
    socket.create_connection(('1.1.1.1',443),timeout=2)
except OSError:
    pass
else:
    raise AssertionError("direct network available")
"""


async def main():
    uid, gid = (int(os.environ["SAGE_SERVER_LINUX_EXECUTION_" + k]) for k in ("UID", "GID"))
    issuer = SandboxGrantIssuer(os.urandom(32))
    provider = LocalWorkspaceSandboxProvider(
        issuer.verification_key, linux_execution_uid=uid, linux_execution_gid=gid,
    )
    ctx = RequestContext(actor=ActorRef(principal_id="acceptance", principal_type=PrincipalType.USER))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        script = root / "skills/sample/scripts/check.py"
        script.parent.mkdir(parents=True)
        script.write_text(CHECK)
        os.chown(tmp, uid, gid)
        spec = ResolvedSandboxSpec(
            resources=ResourceLimits(require_hard_limits=False), architecture="native",
            spec_hash="sha256:acceptance", policy_hash="sha256:acceptance",
            filesystem=FileSystemPolicy(allowed_operations=frozenset(FileOperation)),
            process=ProcessPolicy.model_validate({**SERVER_PROCESS_DEFAULTS, "max_wall_time_seconds": 150}),
            network=NetworkPolicy(mode="public_only"), metadata={"host_workspace": tmp},
        )
        handle = await provider.provision(spec, ctx, run_id="test")
        try:
            argv = ("sh", "-c", SCRIPT, "check", os.readlink("/proc/self/ns/net"))
            request = ProcessRequest(argv=argv, cwd="/workspace")
            intent = OperationIntent(operation="process.run", run_id="test", tool_call_id="check",
                                     sandbox_id=handle.ref.sandbox_id, executable="sh", argv=argv,
                                     path=request.cwd, metadata={"process_request_digest": request.digest()})
            grant = issuer.issue(ref=handle.ref, intent=intent, allowed_operations=frozenset({"process.run"}))
            result = await handle.process.run(request, intent=intent, grant=grant)
            print(result.stdout.decode())
            if result.exit_code:
                raise RuntimeError(result.stderr.decode()[-1200:])
        finally:
            await handle.destroy()


if __name__ == "__main__":
    asyncio.run(main())
