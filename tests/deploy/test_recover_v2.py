from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def monitor(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'deploy'))
    import recover_v2
    return recover_v2


@pytest.fixture
def container():
    return {
        'Id': 'backend-id',
        'Config': {
            'Labels': {'com.docker.compose.project': 'sage-release-green',
                       'com.docker.compose.service': 'sage-server'},
            'Healthcheck': {'Test': ['CMD-SHELL', 'curl http://127.0.0.1:8090/livez']},
        },
        'State': {'Status': 'running', 'Paused': False, 'StartedAt': 'first',
                  'Health': {'Status': 'unhealthy', 'FailingStreak': 3}},
    }


def test_only_active_running_backend_with_repeated_liveness_failures(monitor, container):
    assert monitor.unresponsive(container, 'green')
    assert not monitor.unresponsive(container, 'previous')
    for changes in ({'Status': 'exited'}, {'Paused': True},
                    {'Health': {'Status': 'starting', 'FailingStreak': 3}},
                    {'Health': {'Status': 'unhealthy', 'FailingStreak': 2}}):
        assert not monitor.unresponsive({**container, 'State': {**container['State'], **changes}}, 'green')
    container['Config']['Healthcheck']['Test'] = ['CMD-SHELL', 'curl http://127.0.0.1:8090/readyz']
    assert not monitor.unresponsive(container, 'green')


def test_recheck_incarnation_and_cooldown(monitor, container, monkeypatch, tmp_path):
    fresh = deepcopy(container)
    inspect = Mock(side_effect=lambda name: container if name.startswith('sage-') else fresh)
    monkeypatch.setattr(monitor, 'inspect_container', inspect)
    probe = Mock(return_value=True)
    restart = Mock()
    monkeypatch.setattr(monitor, 'live', probe)
    monkeypatch.setattr(monitor.subprocess, 'run', restart)
    manifest = {'release': 'green', 'api_port': 1234}
    marker = tmp_path / 'last-restart'
    monitor.recover(manifest, marker)
    restart.assert_not_called()
    probe.return_value = False
    fresh['State']['StartedAt'] = 'second'
    monitor.recover(manifest, marker)
    restart.assert_not_called()
    fresh['State']['StartedAt'] = 'first'
    monitor.recover(manifest, marker)
    monitor.recover(manifest, marker)
    restart.assert_called_once_with(['docker', 'restart', '--time', '65', 'backend-id'],
                                    check=True, timeout=100)


def test_healthy_poll_skips_release_lock_and_stale_probe_cannot_restart(monitor, container, monkeypatch, tmp_path):
    pointer = tmp_path / 'current.json'
    pointer.write_text('{"release":"green"}')
    lock = tmp_path / 'release.lock'
    monkeypatch.setattr(monitor, 'RELEASE_LOCK', lock)
    monkeypatch.setattr(monitor, 'inspect_container', lambda _: container)
    recover = Mock()
    monkeypatch.setattr(monitor, 'recover', recover)
    container['State']['Health']['Status'] = 'healthy'
    monitor.recover_current(pointer, tmp_path / 'marker')
    assert not lock.exists()
    container['State']['Health']['Status'] = 'unhealthy'
    monkeypatch.setattr(monitor.fcntl, 'flock', lambda *_: pointer.write_text('{"release":"blue"}'))
    monitor.recover_current(pointer, tmp_path / 'marker')
    assert lock.exists()
    recover.assert_not_called()
