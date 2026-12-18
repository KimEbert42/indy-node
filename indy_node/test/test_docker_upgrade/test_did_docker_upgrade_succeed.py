import tempfile
from datetime import datetime

from indy_node.server.upgrade_log import UpgradeLogData
from indy_node.server.upgrader import Upgrader, _IMAGE_REF_ENV_VAR


def _make_upgrader(tconf):
    data_dir = tempfile.mkdtemp()
    return Upgrader(nodeId=None, nodeName=None, dataDir=data_dir, config=tconf, ledger=None)


def test_matching_image(tconf, monkeypatch):
    upgrader = _make_upgrader(tconf)
    monkeypatch.setenv(_IMAGE_REF_ENV_VAR, 'img:latest')

    ev_data = UpgradeLogData(datetime.utcnow(), '1.2.3', 'some_id', tconf.UPGRADE_ENTRY, image_name='img:latest')
    assert upgrader._did_docker_upgrade_succeed(ev_data) is True


def test_non_matching_image(tconf, monkeypatch):
    upgrader = _make_upgrader(tconf)
    monkeypatch.setenv(_IMAGE_REF_ENV_VAR, 'other-img:1.0')

    ev_data = UpgradeLogData(datetime.utcnow(), '1.2.3', 'some_id', tconf.UPGRADE_ENTRY, image_name='img:latest')
    assert upgrader._did_docker_upgrade_succeed(ev_data) is False


def test_image_ref_not_set(tconf, monkeypatch):
    upgrader = _make_upgrader(tconf)
    monkeypatch.delenv(_IMAGE_REF_ENV_VAR, raising=False)

    ev_data = UpgradeLogData(datetime.utcnow(), '1.2.3', 'some_id', tconf.UPGRADE_ENTRY, image_name='img:latest')
    assert upgrader._did_docker_upgrade_succeed(ev_data) is False
