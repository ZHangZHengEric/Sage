"""Recover the active backend when both Docker and a fresh local liveness probe fail."""
import fcntl
import http.client
import json
from pathlib import Path
import subprocess
import sys
import time

from release_v2 import RELEASE_LOCK


def unresponsive(container, release):
    state = container['State']
    health = state.get('Health', {})
    labels = container['Config']['Labels'] or {}
    probe = container['Config'].get('Healthcheck', {}).get('Test', [])
    return (
        state['Status'] == 'running' and not state['Paused']
        and labels.get('com.docker.compose.project') == 'sage-release-' + release
        and labels.get('com.docker.compose.service') == 'sage-server'
        and any('http://127.0.0.1:8090/livez' in arg for arg in probe)
        and health.get('Status') == 'unhealthy' and health.get('FailingStreak', 0) >= 3
    )


def live(port):
    connection = http.client.HTTPConnection('127.0.0.1', int(port), timeout=4)
    try:
        connection.request('GET', '/livez')
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def inspect_container(name):
    result = subprocess.check_output(['docker', 'container', 'inspect', name], timeout=10)
    return json.loads(result)[0]


def recover(manifest, marker):
    release = manifest['release']
    container = inspect_container('sage-server-v2-' + release)
    if not unresponsive(container, release) or live(manifest['api_port']):
        return
    container_id = container['Id']
    if marker.exists():
        previous, timestamp = marker.read_text().split()
        if previous == container_id and time.monotonic() - float(timestamp) < 600:
            return
    # A manual restart or Docker's restart policy can race the local probe.
    current = inspect_container(container_id)
    if (not unresponsive(current, release)
            or current['State']['StartedAt'] != container['State']['StartedAt']):
        return
    pending = marker.with_suffix('.next')
    pending.write_text(f'{container_id} {time.monotonic()}\n')
    pending.replace(marker)
    print(f'Restarting {release}: {current["State"]["Health"]["FailingStreak"]} failed '
          'liveness probes and failed loopback recheck', flush=True)
    subprocess.run(['docker', 'restart', '--time', '65', container_id], check=True, timeout=100)


def recover_current(pointer, marker):
    # A healthy poll must not contend with the release tool's nonblocking lock.
    release = json.loads(pointer.read_text())['release']
    try:
        container = inspect_container('sage-server-v2-' + release)
    except subprocess.CalledProcessError:
        if json.loads(pointer.read_text())['release'] != release:
            return
        raise
    if not unresponsive(container, release):
        return
    with RELEASE_LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        current = json.loads(pointer.read_text())
        if current['release'] == release:
            recover(current, marker)


if __name__ == '__main__':
    recover_current(Path(sys.argv[1]), Path('/run/sage-v2-recovery/last-restart'))
