import tempfile
from datetime import datetime

from indy_node.server.upgrade_log import UpgradeLogData
from indy_node.server.upgrader import Upgrader

whitelist = ['no Docker image specified']


def _make_upgrader(tconf, monkeypatch):
    data_dir = tempfile.mkdtemp()
    upgrader = Upgrader(nodeId=None, nodeName=None, dataDir=data_dir, config=tconf, ledger=None)
    monkeypatch.setattr(upgrader, '_action_failed', lambda ev_data, reason=None, external_reason=False: None)
    monkeypatch.setattr(upgrader, '_unscheduleAction', lambda: None)
    monkeypatch.setattr(upgrader, 'scheduledAction', None)
    return upgrader


def test_docker_upgrade_schedules_timeout_without_touching_docker(looper, tconf, monkeypatch):
    """With image_name set, Upgrader must not perform the swap itself - it
    only schedules the failure-timeout check and leaves the actual
    `docker compose pull`/`up` to an external watcher/operator (see
    ai/plans/current/20261124-docker-upgrade-option-b-watcher.md)."""
    upgrader = _make_upgrader(tconf, monkeypatch)

    scheduled = []
    monkeypatch.setattr(upgrader, '_schedule', lambda cb, delay: scheduled.append((cb, delay)))
    action_failed_called = []
    monkeypatch.setattr(upgrader, '_action_failed', lambda ev_data, reason=None, external_reason=False: action_failed_called.append(reason))

    ev_data = UpgradeLogData(datetime.utcnow(), '1.2.3', 'some_id', tconf.UPGRADE_ENTRY, image_name='img:latest')
    looper.run(upgrader._sendUpgradeRequest(ev_data, 10))

    assert len(scheduled) == 1
    assert action_failed_called == []


def test_docker_upgrade_no_image(looper, tconf, monkeypatch):
    upgrader = _make_upgrader(tconf, monkeypatch)

    action_failed_called = []
    monkeypatch.setattr(upgrader, '_action_failed', lambda ev_data, reason=None, external_reason=False: action_failed_called.append(reason))

    ev_data = UpgradeLogData(datetime.utcnow(), '1.2.3', 'some_id', tconf.UPGRADE_ENTRY)
    looper.run(upgrader._sendUpgradeRequest(ev_data, 10))

    assert len(action_failed_called) == 1
    assert 'no Docker image specified' in action_failed_called[0]
