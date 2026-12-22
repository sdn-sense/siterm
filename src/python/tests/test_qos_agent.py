# pylint: disable=missing-function-docstring,missing-module-docstring,too-many-instance-attributes,arguments-differ,protected-access
"""Agent side of admin QoS: apply flow, rollback, conflicts, disable, Ruler wiring."""

import json
import logging
import os

import pytest

from SiteRMAgent.Ruler.Components import QOS as qosmod
from SiteRMAgent.Ruler.Components.QOS import QOS
from SiteRMAgent.Ruler.Ruler import Ruler
from SiteRMLibs.CustomExceptions import (
    ConfigException,
    FailedGetDataFromFE,
    FailedInterfaceCommand,
)

REAL_GET_ALL_QOSED = QOS.getAllQOSed  # Harness overrides it
ADMIN = "interface eth0 eth0-out output rate 100gbit\n  class atlas commit 32gbit max 100gbit\n    match6 dst fd00:1::/64\n"
SENSE = "# SENSE L3\ninterface46 eth0 eth0-output output rate 90000mbit\n  # priority0 belongs to urn:ogf:network:x:1 service\n  class priority0 commit 1000mbit max 2000mbit\n"


class Cfg:
    """Minimal stand in for the SiteRM config object."""

    def __init__(self, **flags):
        self.data = {("agent", "norules"): False, ("agent", "noqos"): False, ("agent", "interfaces"): ["eth0"], ("qos", "admin_control"): True, ("qos", "policy"): "hostlevel"}
        self.data.update({("qos", k): v for k, v in flags.items() if k == "admin_control"})
        self.data.update({("agent", k): v for k, v in flags.items() if k != "admin_control"})

    def get(self, key, sub, default=None):
        if key == "eth0":
            return {"bwParams": {"maximumCapacity": 100000, "reservedCapacity": 1000}}
        return self.data.get((key, sub), default)

    def getboolean(self, key, sub):
        return bool(self.data.get((key, sub)))


class Harness(QOS):
    """QOS with every outside effect (FE, fireqos, tc, files in /etc) replaced by recorders."""

    def __init__(self, tmp, desired, sense="", startFails=False, **flags):
        self.config = Cfg(**flags)
        self.logger = logging.getLogger("t")
        self.workDir = str(tmp)
        self.sitename, self.hostname = "T2", "h1"
        QOS.__init__(self)
        self.activeNow = self.activeNew = {}
        self.desired, self.sense, self.startFails = desired, sense, startFails
        self.fireqos = str(tmp / "fireqos.conf")
        self.cmds, self.reports, self.ruleFiles, self.active = [], [], [], True
        self.ok = True

    def getData(self, url):
        if self.desired is None:
            raise FailedGetDataFromFE("down")
        if url.endswith("/qosstop"):
            return {}
        return self.desired

    @property
    def requestHandler(self):
        return self

    def makeHttpCall(self, verb, url, **kw):
        assert verb == "PUT" and url.endswith("/qos/h1/status")
        self.reports.append(kw["data"])
        return {}, 200 if self.ok else 500, "x", False

    def fireqosActive(self):  # pylint: disable=invalid-overridden-method
        return ["eth0"] if self.active else []

    def getAllQOSed(self):
        self.getParams()
        path = os.path.join(self.workDir, f"sense{len(self.ruleFiles)}")
        with open(path, "w", encoding="utf-8") as fd:
            fd.write(self.sense)
        self.ruleFiles.append(path)
        return path

    def restartQos(self):
        with open(self.fireqos, encoding="utf-8") as fd:
            self.cmds.append(fd.read())
        if self.startFails and "SiteRM admin QoS begin" in self.cmds[-1]:
            raise FailedInterfaceCommand("Command: fireqos start, Err: bad line 3, ReturnCode: 1")


@pytest.fixture(autouse=True)
def patched(monkeypatch, tmp_path):
    """Point fireqos.conf into tmp and stub tc."""
    monkeypatch.setattr(qosmod, "FIREQOS_CONF", str(tmp_path / "fireqos.conf"))
    monkeypatch.setattr(qosmod, "externalCommand", lambda cmd: ("[]", ""))
    monkeypatch.setattr(qosmod, "getInterfaceSpeed", lambda intf: 100000)


def state(tmp):
    with open(tmp / "adminqos.json", encoding="utf-8") as fd:
        return json.load(fd)


def test_apply_writes_admin_first_then_sense_and_reports(tmp_path):
    h = Harness(tmp_path, {"version": 3, "enabled": True, "config": ADMIN}, sense=SENSE.replace("eth0", "eth1"))
    h.adminQoS()
    conf = (tmp_path / "fireqos.conf").read_text()
    assert conf.index("SiteRM admin QoS begin, version 3") < conf.index("interface46 eth1")
    assert state(tmp_path) == {"version": 3, "enabled": True, "committed": {"eth0": 32000}}
    assert h.reports[-1]["state"] == "applied" and h.reports[-1]["applied"]["committed"] == {"eth0": 32000}
    assert "class atlas" in h.reports[-1]["applied"]["admin"]


def test_input_block_reports_ifb_tc(tmp_path, monkeypatch):
    calls = []

    def fakeTc(cmd):
        calls.append(cmd)
        return "[]", ""

    monkeypatch.setattr(qosmod, "externalCommand", fakeTc)
    cfg = ADMIN + "interface eth0 eth0-in input rate 100gbit\n  class a commit 1gbit\n    match all\n"
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": cfg})
    h.adminQoS()
    assert set(h.reports[-1]["applied"]["tc"]) == {"eth0", "eth0-ifb"}
    assert calls == ["tc -j -s class show dev eth0", "tc -j -s class show dev eth0-ifb"]


def test_output_only_has_no_ifb_tc(tmp_path):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": ADMIN})
    h.adminQoS()
    assert set(h.reports[-1]["applied"]["tc"]) == {"eth0"}


def test_same_version_is_noop(tmp_path):
    h = Harness(tmp_path, {"version": 3, "enabled": True, "config": ADMIN})
    h.adminQoS()
    before, calls = (tmp_path / "fireqos.conf").read_text(), len(h.cmds)
    h.adminQoS()
    assert len(h.reports) == 1 and len(h.cmds) == calls
    assert (tmp_path / "fireqos.conf").read_text() == before


def test_validation_failure_keeps_rules_and_reports_failed(tmp_path):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": "interface eth9 x input rate 1gbit\n"})
    h.adminQoS()
    assert h.reports[-1]["state"] == "failed" and "line 1" in h.reports[-1]["error"]
    assert not (tmp_path / "fireqos.conf").exists() and not (tmp_path / "adminqos.json").exists()


def test_oversubscribed_is_rejected_on_agent(tmp_path):
    cfg = "interface eth0 e output rate 100gbit\n  class a commit 99500mbit\n"
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": cfg})
    h.adminQoS()
    assert h.reports[-1]["state"] == "failed" and "exceed" in h.reports[-1]["error"]


def test_failed_start_restores_backup_and_reports_stderr(tmp_path):
    old = "interface eth0 old output rate 1gbit\n  class default commit 1mbit\n"
    (tmp_path / "fireqos.conf").write_text(old)
    h = Harness(tmp_path, {"version": 4, "enabled": True, "config": ADMIN}, startFails=True)
    h.adminQoS()
    assert (tmp_path / "fireqos.conf").read_text() == old
    assert h.cmds[-1] == old  # started again with the old rules
    assert h.reports[-1]["state"] == "failed" and "bad line 3" in h.reports[-1]["error"]
    assert not any(p.name.startswith(".tmp-") for p in tmp_path.iterdir())
    # no flapping: next run does not touch fireqos again, but reports the failure again
    calls = len(h.cmds)
    h.adminQoS()
    assert len(h.cmds) == calls and h.reports[-1]["state"] == "failed" and "bad line 3" in h.reports[-1]["error"]
    # a new version is tried again
    h.desired = {"version": 5, "enabled": True, "config": ADMIN}
    h.startFails = False
    h.adminQoS()
    assert h.reports[-1]["state"] == "applied" and state(tmp_path)["version"] == 5


def test_failed_start_without_previous_file_removes_new_one(tmp_path):
    h = Harness(tmp_path, {"version": 4, "enabled": True, "config": ADMIN}, startFails=True)
    h.adminQoS()
    assert not (tmp_path / "fireqos.conf").exists() and h.reports[-1]["state"] == "failed"


def test_conflict_with_sense_hostlevel_fails(tmp_path):
    h = Harness(tmp_path, {"version": 2, "enabled": True, "config": ADMIN}, sense=SENSE)
    h.adminQoS()
    assert h.reports[-1]["state"] == "failed"
    assert h.reports[-1]["error"] == "device eth0 used by admin QoS and SENSE L3 delta urn:ogf:network:x:1"
    assert not (tmp_path / "fireqos.conf").exists()


def test_sense_arriving_later_on_admin_device_is_dropped_not_merged(tmp_path):
    h = Harness(tmp_path, {"version": 2, "enabled": True, "config": ADMIN})
    h.adminQoS()
    h.sense = SENSE
    h.startqos()
    conf = (tmp_path / "fireqos.conf").read_text()
    assert conf.count("interface") == 1 and "priority0" not in conf


def test_admin_device_without_commit_is_still_tracked_for_conflicts(tmp_path):
    cfg = "interface eth0 e output rate 100gbit\n  class default commit 1gbit\n    match all\n"
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": cfg})
    h.adminQoS()
    assert state(tmp_path)["committed"] == {"eth0": 0}
    h2 = Harness(tmp_path, None, sense=SENSE)
    h2.adminQoS()  # loads adminqos.json
    h2.startqos()
    assert (tmp_path / "fireqos.conf").read_text().count("interface") == 1


def test_privatens_master_nic_conflict_is_detected(tmp_path):
    h = Harness(tmp_path, {"version": 2, "enabled": True, "config": ADMIN}, sense=SENSE)
    h.qosPolicy = "privatens"
    h.adminQoS()
    assert h.reports[-1]["state"] == "failed" and "used by admin QoS and SENSE L3 delta" in h.reports[-1]["error"]


def test_late_conflict_drops_only_the_conflicting_block(tmp_path):
    h = Harness(tmp_path, {"version": 2, "enabled": True, "config": ADMIN})
    h.adminQoS()
    vlan = "interface vlan.100 eth0-100 bidirectional rate 5000mbit\n  class default rate 5000mbit\n"
    h.sense = vlan + SENSE
    h.startqos()
    conf = (tmp_path / "fireqos.conf").read_text()
    assert "interface vlan.100" in conf and "class atlas" in conf and "priority0" not in conf


def test_failed_marker_branch_restarts_dead_fireqos_on_admin_only_site(tmp_path):
    (tmp_path / "fireqos.conf").write_text("interface eth0 old output rate 1gbit\n  class default commit 1mbit\n")
    h = Harness(tmp_path, {"version": 4, "enabled": True, "config": ADMIN}, startFails=True, noqos=True)
    h.adminQoS()
    assert h.reports[-1]["state"] == "failed"
    h.active = False
    calls = len(h.cmds)
    h.adminQoS()
    assert len(h.cmds) == calls + 1 and h.reports[-1]["state"] == "failed"


def test_getAllQOSed_removes_temp_file_on_error(tmp_path, monkeypatch):
    h = Harness(tmp_path, None)
    names = []

    def boom(tmpFile):
        names.append(tmpFile.name)
        raise ConfigException("bad")

    monkeypatch.setattr(QOS, "addVlanQoS", lambda self, fd: boom(fd))
    with pytest.raises(ConfigException):
        REAL_GET_ALL_QOSED(h)
    assert names and not os.path.exists(names[0])


def test_disable_drops_admin_keeps_sense(tmp_path):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": ADMIN}, sense=SENSE.replace("eth0", "eth1"))
    h.adminQoS()
    h.desired = {"version": 2, "enabled": False, "config": ADMIN}
    h.adminQoS()
    conf = (tmp_path / "fireqos.conf").read_text()
    assert conf == SENSE.replace("eth0", "eth1") and "admin" not in conf
    assert state(tmp_path) == {"version": 2, "enabled": False, "committed": {}}
    assert h.reports[-1]["state"] == "disabled" and h.reports[-1]["applied"]["committed"] == {}
    assert not (tmp_path / "adminqos.conf").exists()


def test_state_not_saved_when_report_fails(tmp_path):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": ADMIN})
    h.ok = False
    h.adminQoS()
    assert not (tmp_path / "adminqos.json").exists()
    h.ok = True
    h.adminQoS()
    assert state(tmp_path)["version"] == 1 and len(h.reports) == 2


def test_no_desired_from_fe_keeps_state(tmp_path):
    h = Harness(tmp_path, None)
    h.adminQoS()
    assert not h.reports and not (tmp_path / "fireqos.conf").exists()


def test_getParams_subtracts_admin_commit(tmp_path):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": ADMIN})
    h.adminCommitted = {"eth0": 32000}
    h.getParams()
    assert h.params["eth0"]["intf_max"] == 100000 - 1000 - 32000


def test_startqos_keeps_admin_section_when_sense_changes(tmp_path):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": ADMIN})
    h.adminQoS()
    h.sense = SENSE.replace("eth0", "eth1")
    h.startqos()
    conf = (tmp_path / "fireqos.conf").read_text()
    assert "class atlas" in conf and "interface46 eth1" in conf


@pytest.mark.parametrize("flags", [{"norules": True}, {"noqos": True}, {"norules": True, "noqos": True}])
def test_norules_noqos_still_fetch_desired_and_apply_admin(tmp_path, flags):
    h = Harness(tmp_path, {"version": 1, "enabled": True, "config": ADMIN}, sense=SENSE.replace("eth0", "eth1"), **flags)
    h.adminQoS()
    assert h.reports[-1]["state"] == "applied"
    conf = (tmp_path / "fireqos.conf").read_text()
    assert "class atlas" in conf and "eth1" not in conf  # SENSE sections are not written when SENSE QoS is off
    assert not h.ruleFiles or all(not os.path.exists(p) for p in h.ruleFiles)


def test_ruler_startwork_calls_adminqos_before_norules(tmp_path, monkeypatch):
    order = []
    ruler = Ruler.__new__(Ruler)
    ruler.config, ruler.workDir, ruler.logger = Cfg(norules=True), str(tmp_path), logging.getLogger("t")
    ruler.activeDeltas, ruler.activeNow = {}, {}
    monkeypatch.setattr(Ruler, "getAllOverlaps", lambda self, _d: {})
    monkeypatch.setattr(Ruler, "getActiveDeltas", lambda self: {})
    monkeypatch.setattr(Ruler, "adminQoS", lambda self: order.append("admin"))
    ruler.siteDB = type("DB", (), {"dumpFileContentAsJson": staticmethod(lambda *a: None)})()
    ruler.startwork()
    assert order == ["admin"]
    ruler.config = Cfg(norules=True, admin_control=False)
    ruler.startwork()
    assert order == ["admin"]


def test_ruler_survives_adminqos_crash(tmp_path, monkeypatch):
    ruler = Ruler.__new__(Ruler)
    ruler.config, ruler.workDir, ruler.logger = Cfg(norules=False), str(tmp_path), logging.getLogger("t")
    ruler.activeDeltas, ruler.activeNow = {}, {}
    reached = []
    monkeypatch.setattr(Ruler, "layer2", None, raising=False)
    monkeypatch.setattr(Ruler, "layer3", None, raising=False)
    monkeypatch.setattr(Ruler, "getAllOverlaps", lambda self, _d: {})
    monkeypatch.setattr(Ruler, "getActiveDeltas", lambda self: {})
    monkeypatch.setattr(Ruler, "adminQoS", lambda self: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(Ruler, "activeEnsure", lambda self, key, call: reached.append(key))
    monkeypatch.setattr(Ruler, "startdscp", lambda self: None)
    monkeypatch.setattr(Ruler, "qosStopped", lambda self: {})
    monkeypatch.setattr(Ruler, "startqos", lambda self: None)
    ruler.config.data[("agent", "nodscp")] = True
    ruler.siteDB = type("DB", (), {"dumpFileContentAsJson": staticmethod(lambda *a: None)})()
    ruler.startwork()
    assert reached == ["vsw", "rst", "kube"]
