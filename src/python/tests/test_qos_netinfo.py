# pylint: disable=missing-function-docstring,missing-module-docstring,too-many-instance-attributes,arguments-differ,protected-access,unused-argument
"""NetInfo reports bandwidth minus what the applied admin QoS policy committed."""

import json
import logging

import pytest

from SiteRMAgent.RecurringActions.Plugins import NetInfo as netmod
from SiteRMAgent.RecurringActions.Plugins.NetInfo import NetInfo


class Cfg:
    """Minimal stand in for the SiteRM config object."""

    def __init__(self, tmp, adminControl=True):
        self.tmp, self.adminControl = tmp, adminControl
        self.config = {"MAIN": {}}

    def get(self, key, sub, default=None):
        if key == "agent" and sub == "interfaces":
            return ["eth0"]
        if key == "agent" and sub == "hostname":
            return "h1"
        if key == "general" and sub == "privatedir":
            return str(self.tmp)
        if key == "eth0" and sub == "bwParams":
            return {"reservedCapacity": 1000}
        return {"vlan_range": [], "vlan_range_list": [], "shared": False}.get(sub, default)

    def getboolean(self, key, sub):
        return self.adminControl

    def has_option(self, *_args):
        return False


@pytest.fixture(name="workdir")
def _workdir(tmp_path, monkeypatch):
    monkeypatch.setattr(netmod, "getInterfaceSpeed", lambda intf: 100000)
    monkeypatch.setattr(NetInfo, "bwCalculatereservableServer", lambda self, config, host, port, maxbw, **kw: maxbw)
    path = tmp_path / "SiteRM" / "RulerAgent"
    path.mkdir(parents=True)
    return path


def bw(tmp_path, **kw):
    info = NetInfo(Cfg(tmp_path, **kw), logging.getLogger("t"))
    return info._getconfig()["eth0"]["bwParams"]  # pylint: disable=protected-access


def test_committed_is_subtracted(workdir, tmp_path):
    (workdir / "adminqos.json").write_text(json.dumps({"version": 2, "enabled": True, "committed": {"eth0": 10000}}))
    out = bw(tmp_path)
    assert out["maximumCapacity"] == 89000 and out["reservableCapacity"] == 89000 and out["availableCapacity"] == 89000


def test_other_device_commit_is_ignored(workdir, tmp_path):
    (workdir / "adminqos.json").write_text(json.dumps({"version": 2, "enabled": True, "committed": {"eth9": 10000}}))
    assert bw(tmp_path)["maximumCapacity"] == 99000


@pytest.mark.parametrize("content", [None, "", "{not json", "[]", '{"committed": null}', '{"committed": {"eth0": "x"}}', '{"version": 1}'])
def test_missing_or_broken_file_means_zero(workdir, tmp_path, content):
    if content is not None:
        (workdir / "adminqos.json").write_text(content)
    assert bw(tmp_path)["maximumCapacity"] == 99000


def test_never_negative(workdir, tmp_path):
    (workdir / "adminqos.json").write_text(json.dumps({"version": 2, "enabled": True, "committed": {"eth0": 500000}}))
    out = bw(tmp_path)
    assert out["maximumCapacity"] == 0 and out["reservableCapacity"] == 0


def test_negative_commit_does_not_add_capacity(workdir, tmp_path):
    (workdir / "adminqos.json").write_text(json.dumps({"version": 2, "enabled": True, "committed": {"eth0": -5}}))
    assert bw(tmp_path)["maximumCapacity"] == 99000


def test_admin_control_off_ignores_stale_file(workdir, tmp_path):
    (workdir / "adminqos.json").write_text(json.dumps({"version": 2, "enabled": True, "committed": {"eth0": 10000}}))
    assert bw(tmp_path, adminControl=False)["maximumCapacity"] == 99000
