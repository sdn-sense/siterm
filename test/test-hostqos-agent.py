# pylint: disable=line-too-long,protected-access,too-few-public-methods,attribute-defined-outside-init
# pylint: disable=super-init-not-called,too-many-instance-attributes,too-many-arguments,too-many-positional-arguments,consider-using-with
"""Unit tests for the Agent side of host QoS: FireQOS classes, merged blocks, budget, state reports and rollback.

No FireQOS, no Frontend: the Frontend answer, config and commands are faked.

Run:
    cd test
    TZ=UTC python3 -m unittest test-hostqos-agent
"""

import os
import tempfile
import unittest
from unittest import mock

from SiteRMAgent.Ruler.Components import QOS as QOSModule
from SiteRMAgent.Ruler.Components.QOS import QOS
from SiteRMAgent.Ruler.OverlapLib import OverlapLib
from SiteRMLibs.BWService import BWService
from SiteRMLibs.CustomExceptions import FailedGetDataFromFE, FailedInterfaceCommand
from SiteRMLibs.timing import Timing

SITE = "T0_TEST"
U1 = "urn:ogf:network:example.org:2026:service+hostqos:conn+local+u1:qos+atlas"
U2 = "urn:ogf:network:example.org:2026:service+hostqos:conn+local+u1:qos+cms"


def setUpModule():
    """getParams asks the kernel for the link speed even when maximumCapacity is set; there is no /sys here."""
    for patch in (
        mock.patch.object(QOSModule, "getInterfaceSpeed", return_value=100000),
        mock.patch.object(QOS, "_deviceExists", staticmethod(lambda device: device != "missing0")),
    ):
        patch.start()
        unittest.addModuleCleanup(patch.stop)


class FakeConfig:
    """Section/option config with defaults."""

    def __init__(self, data):
        self.data = data

    def get(self, section, option, default=None):
        """Return an option or default."""
        return self.data.get(section, {}).get(option, default)

    def has_option(self, section, option):
        """Return True when the option is set."""
        return option in self.data.get(section, {})


class FakeRuler(QOS, OverlapLib, BWService, Timing):
    """QOS with faked config, Frontend and local addresses."""

    def __init__(self, shares, shaping="bidirectional"):
        self.config = FakeConfig(
            {
                "qos": {"policy": "hostlevel", "shaping": shaping, "qos_params": "balanced", "class_max": False},
                "agent": {"interfaces": ["enp1"]},
                "enp1": {"bwParams": {"maximumCapacity": 100000, "reservedCapacity": 1000}},
            }
        )
        self.logger = mock.Mock()
        self.sitename, self.hostname = SITE, "dtn1"
        self.requestHandler = mock.Mock()
        self.getData = mock.Mock(return_value=shares)
        self.activeDeltas, self.activeNow = {}, {}
        QOS.__init__(self)
        self.allIPs = {"ipv4": {}, "ipv6": {"2001:db8:10:1::10/64": [{"intf": "enp1", "master": "enp1"}]}}


class L3Ruler(FakeRuler):
    """FakeRuler with two NICs, one VLAN on each and one L3 request per NIC: on vlan.3000 (master enp1) and on enp2."""

    def __init__(self, policy, shaping, classmax=False, shares=()):
        super().__init__(list(shares), shaping)
        self.qosPolicy, self.classmax = policy, classmax
        self.config.data["agent"]["interfaces"] = ["enp1", "enp2"]
        self.config.data["enp2"] = {"bwParams": {"maximumCapacity": 25000, "reservedCapacity": 500}}
        totals = [{"2001:db8:1::/64": 200000, "2001:db8:2::/64": 50000}]
        self.getData = mock.Mock(side_effect=lambda path: totals if "qosdata" in path else list(shares))
        vlan1 = {"hasLabel": {"value": 100}, "hasService": {"type": "guaranteedCapped", "reservableCapacity": 10000, "unit": "mbps", "uri": "urn:v"}}
        vlan2 = {"hasLabel": {"value": 200}, "hasService": {"type": "bestEffort", "reservableCapacity": 2000, "unit": "mbps", "uri": "urn:v2"}}
        self.activeDeltas = {"output": {"vsw": {"urn:c1": {"_params": {}, "dtn1": {"enp1": vlan1}}, "urn:c2": {"_params": {}, "dtn1": {"enp2": vlan2}}}}}
        rules1, rules2 = {"reservableCapacity": 20000, "unit": "mbps"}, {"reservableCapacity": 8000, "unit": "mbps"}
        self.activeNow = {
            "vlan.3000": {"urn:r1": {"src_ipv4": "", "src_ipv6": "2001:db8:1::/64", "master_intf": "enp1", "rules": rules1, "dst_ipv6": ["2001:db8:99::/64"], "dst_ipv4": ["10.9.0.0/16"]}},
            "enp2": {"urn:r2": {"src_ipv4": "", "src_ipv6": "2001:db8:2::/64", "master_intf": "enp2", "rules": rules2, "dst_ipv6": ["2001:db8:98::/64"]}},
        }


def share(uri=U1, commit=32000, mx=100000, prefixes=("2001:db8:10:1::/64",), intf="enp1", state="", device=None):
    """One /frontend/hostqos entry."""
    out = {"uri": uri, "name": uri.rsplit("+", 1)[-1], "intf": intf, "commit": commit, "max": mx, "prefixes": list(prefixes), "state": state}
    return {**out, "device": device} if device else out


def vlanDelta(vlan=100, mbps=10000):
    """activeDeltas with one guaranteedCapped VLAN on dtn1 enp1."""
    svc = {"type": "guaranteedCapped", "reservableCapacity": mbps, "unit": "mbps", "uri": "urn:vlan:svc"}
    return {"output": {"vsw": {"urn:conn1": {"_params": {}, "dtn1": {"enp1": {"hasLabel": {"value": vlan}, "hasService": svc}}}}}}


def written(ruler):
    """Run getAllQOSed and return the file text."""
    fname = ruler.getAllQOSed()
    with open(fname, encoding="utf-8") as fd:
        text = fd.read()
    os.unlink(fname)
    return text


HOSTQOS_ONLY = """
# SENSE host QoS
interface46 enp1 enp1-input input rate 100000mbit balanced
  # hostqos {U1}
  class hq0 commit 32000mbit max 100000mbit
    match6 dst 2001:db8:10:1::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max 100000mbit
    match all

# SENSE host QoS
interface46 enp1 enp1-output output rate 100000mbit balanced
  # hostqos {U1}
  class hq0 commit 32000mbit max 100000mbit
    match6 src 2001:db8:10:1::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max 100000mbit
    match all
""".replace("{U1}", U1)

L3 = {"enp1": {"items": [{"reqRate": 5000, "uri": "urn:route1", "bwDict": {"dst_ipv6": ["2001:db8:99::/64"]}}], "total": 6000, "reserved": 1000, "master_intf": "enp1"}}

# Output of the unchanged L3-only writer for L3 with egress shaping.
L3_ONLY = """
# SENSE L3 Routing Private NS Request
interface46 enp1 enp1-output output rate 6000mbit balanced
  # priority0 belongs to urn:route1 service
  class priority0 commit 5000mbit max 6000mbit
    match6 dst 2001:db8:99::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max 6000mbit
    match all
"""

# fireqos.conf of the writer before host QoS for L3Ruler; {R1} and {R2} are the enp1 and enp2 L3 block rates, which depend on class_max.
VLANS = """# SENSE VLAN 100 enp1 10000mbit Class: guaranteedCapped
# Request: urn:v
# --------------------------------------------------------------------------------
interface vlan.100 enp1-100 {DIR} rate 10000mbit
# --------------------------------------------------------------------------------

# SENSE VLAN 200 enp2 2000mbit Class: bestEffort
# Request: urn:v2
# --------------------------------------------------------------------------------
interface vlan.200 enp2-200 {DIR} rate 2450mbit
  class default rate 2000mbit
# --------------------------------------------------------------------------------

"""

PRIVATENS_BIDIRECTIONAL = (
    VLANS.replace("{DIR}", "bidirectional")
    + """
# SENSE L3 Routing Private NS Request
interface46 enp1 enp1-input input rate {R1}mbit balanced
  # priority0 belongs to urn:r1 service
  class priority0 commit 8900mbit max {R1}mbit
    match src 10.9.0.0/16
    match6 src 2001:db8:99::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max {R1}mbit
    match all

# SENSE L3 Routing Private NS Request
interface46 enp2 enp2-input input rate {R2}mbit balanced
  # priority0 belongs to urn:r2 service
  class priority0 commit 3600mbit max {R2}mbit
    match6 src 2001:db8:98::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 500mbit max {R2}mbit
    match all

# SENSE L3 Routing Private NS Request
interface46 enp1 enp1-output output rate {R1}mbit balanced
  # priority0 belongs to urn:r1 service
  class priority0 commit 8900mbit max {R1}mbit
    match dst 10.9.0.0/16
    match6 dst 2001:db8:99::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max {R1}mbit
    match all

# SENSE L3 Routing Private NS Request
interface46 enp2 enp2-output output rate {R2}mbit balanced
  # priority0 belongs to urn:r2 service
  class priority0 commit 3600mbit max {R2}mbit
    match6 dst 2001:db8:98::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 500mbit max {R2}mbit
    match all
"""
)

HOSTLEVEL_EGRESS = (
    VLANS.replace("{DIR}", "output")
    + """
# SENSE L3 Routing Private NS Request
interface46 vlan.3000 vlan.3000-output output rate {R1}mbit balanced
  # priority0 belongs to urn:r1 service
  class priority0 commit 8900mbit max {R1}mbit
    match dst 10.9.0.0/16
    match6 dst 2001:db8:99::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max {R1}mbit
    match all

# SENSE L3 Routing Private NS Request
interface46 enp2 enp2-output output rate {R2}mbit balanced
  # priority0 belongs to urn:r2 service
  class priority0 commit 3600mbit max {R2}mbit
    match6 dst 2001:db8:98::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 500mbit max {R2}mbit
    match all
"""
)

# Host QoS class merged into the L3 block on the same NIC, bidirectional: host QoS classes first, matched on the local side.
MERGED_BIDIRECTIONAL = """
# SENSE L3 Routing Private NS Request
interface46 enp1 enp1-input input rate 100000mbit balanced
  # hostqos {U1}
  class hq0 commit 32000mbit max 100000mbit
    match6 dst 2001:db8:10:1::/64
  # priority0 belongs to urn:route1 service
  class priority0 commit 5000mbit max 6000mbit
    match6 src 2001:db8:99::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max 100000mbit
    match all

# SENSE L3 Routing Private NS Request
interface46 enp1 enp1-output output rate 100000mbit balanced
  # hostqos {U1}
  class hq0 commit 32000mbit max 100000mbit
    match6 src 2001:db8:10:1::/64
  # priority0 belongs to urn:route1 service
  class priority0 commit 5000mbit max 6000mbit
    match6 dst 2001:db8:99::/64
  # Default - all remaining traffic gets mapped to default class
  class default commit 1000mbit max 100000mbit
    match all
""".replace("{U1}", U1)


def blocks(text):
    """Return the FireQOS blocks of text keyed by '<device> <name>'."""
    out = {}
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("interface46 "):
                key = " ".join(line.split()[1:3])
                out[key] = out.get(key, "") + block
    return out


class WriterTest(unittest.TestCase):
    """FireQOS text for host QoS classes."""

    def test_hostqos_only(self):
        """One block per direction on the NIC rate; prefixes match dst on input and src on output."""
        self.assertEqual(written(FakeRuler([share()])), HOSTQOS_ONLY)

    def test_vlan_commit_in_default(self):
        """VLAN commits on the NIC go into the default class of the host QoS block."""
        ruler = FakeRuler([share()], shaping="egress")
        ruler.activeDeltas = vlanDelta()
        text = written(ruler)
        self.assertIn("interface vlan.100 enp1-100 output rate 10000mbit\n", text)
        self.assertIn("  class default commit 11000mbit max 100000mbit\n", text)
        self.assertEqual(ruler.params["enp1"]["intf_max"], 100000 - 1000 - 10000 - 32000)

    def test_ipv4_and_cap(self):
        """IPv4 prefixes use match; max is capped at the block rate."""
        text = written(FakeRuler([share(mx=400000, prefixes=["10.1.0.0/24"])], shaping="egress"))
        self.assertIn("  class hq0 commit 32000mbit max 100000mbit\n    match src 10.1.0.0/24\n", text)

    def test_l3_only_unchanged(self):
        """Without host QoS classes the L3 block is written as before."""
        ruler = FakeRuler([], shaping="egress")
        ruler.getParams()
        with tempfile.TemporaryFile("w+") as fd:
            ruler.prepareQoSFileL3(fd, L3)
            fd.seek(0)
            self.assertEqual(fd.read(), L3_ONLY)

    def test_l3_only_golden(self):
        """Without host QoS classes fireqos.conf is byte-identical to the writer before host QoS, with class_max off and on."""
        for policy, shaping, golden in (("privatens", "bidirectional", PRIVATENS_BIDIRECTIONAL), ("hostlevel", "egress", HOSTLEVEL_EGRESS)):
            for classmax, (rate1, rate2) in ((False, ("9900", "4100")), (True, ("90000", "23000"))):
                with self.subTest(policy=policy, classmax=classmax):
                    self.assertEqual(written(L3Ruler(policy, shaping, classmax)), golden.replace("{R1}", rate1).replace("{R2}", rate2))

    def test_merged_with_l3(self):
        """Host QoS classes on the L3 NIC go into the L3 block before the L3 classes, on the NIC rate; no second block."""
        ruler = FakeRuler([share()], shaping="egress")
        ruler.getParams()
        ruler.addHostQoS()
        with tempfile.TemporaryFile("w+") as fd:
            ruler.prepareQoSFileL3(fd, L3)
            ruler.addHostQoSBlocks(fd)
            fd.seek(0)
            text = fd.read()
        self.assertEqual(text.count("interface46 enp1 enp1-output"), 1)
        self.assertIn("interface46 enp1 enp1-output output rate 100000mbit balanced\n", text)
        self.assertLess(text.index("class hq0"), text.index("class priority0"))
        self.assertIn("  class default commit 1000mbit max 100000mbit\n", text)

    def test_merged_bidirectional(self):
        """In a merged block host QoS classes come first in both directions: input matches the host prefix as dst and the L3 range as src."""
        for shaping, expected in (("bidirectional", MERGED_BIDIRECTIONAL), ("ingress", MERGED_BIDIRECTIONAL[: MERGED_BIDIRECTIONAL.index("\n# SENSE", 1)])):
            with self.subTest(shaping=shaping):
                ruler = FakeRuler([share()], shaping=shaping)
                ruler.getParams()
                ruler.addHostQoS()
                with tempfile.TemporaryFile("w+") as fd:
                    ruler.prepareQoSFileL3(fd, L3)
                    ruler.addHostQoSBlocks(fd)
                    fd.seek(0)
                    self.assertEqual(fd.read(), expected)

    def test_vlan_device_widens_l3_block(self):
        """A host QoS class on a VLAN device of the L3 NIC widens the L3 block on the NIC to the NIC rate, so the class is not capped there."""
        text = written(L3Ruler("privatens", "egress", shares=[share(U2, 5000, prefixes=["2001:db8:20:1::/80"], device="sensexrd1")]))
        self.assertIn("interface46 enp1 enp1-output output rate 100000mbit balanced\n", text)
        self.assertIn("interface46 sensexrd1 sensexrd1-output output rate 100000mbit balanced\n", text)

    def test_merged_by_device(self):
        """hostlevel: a class leaving through the device that carries the L3 IP goes into that L3 block; no second block for the device."""
        text = written(L3Ruler("hostlevel", "egress", shares=[share(U1, 20000, prefixes=["10.50.0.0/24"], device="vlan.3000")]))
        self.assertEqual(text.count("interface46 vlan.3000 "), 1)
        block = blocks(text)["vlan.3000 vlan.3000-output"]
        self.assertIn(
            "interface46 vlan.3000 vlan.3000-output output rate 100000mbit balanced\n  # hostqos " + U1 + "\n  class hq0 commit 20000mbit max 100000mbit\n    match src 10.50.0.0/24\n", block
        )
        self.assertLess(block.index("class hq0"), block.index("class priority0"))
        self.assertIn("  class default commit 1000mbit max 100000mbit\n", block)

    def test_no_warning_for_local_prefix(self):
        """A host QoS prefix that is not a host address (pod or namespace range) logs no warning."""
        ruler = FakeRuler([share(prefixes=["2001:db8:77::/64"])])
        ruler.getParams()
        ruler.addHostQoS()
        ruler.logger.warning.assert_not_called()
        self.assertEqual([cls["uri"] for cls in ruler.hostQoS["enp1"]], [U1])


class DeviceTest(unittest.TestCase):
    """Classes that leave through a VLAN device are shaped on that device and charged to the parent NIC."""

    def test_vlan_device_block(self):
        """One NIC class and one VLAN-device class: two blocks, default on the VLAN device keeps only the reserve, both commits charged to enp1."""
        ruler = FakeRuler([share(U1, 8000), share(U2, 5000, prefixes=["2001:db8:20:1::/80"], device="sensexrd1")], shaping="egress")
        text = written(ruler)
        self.assertIn("interface46 enp1 enp1-output output rate 100000mbit balanced\n  # hostqos " + U1, text)
        self.assertIn("interface46 sensexrd1 sensexrd1-output output rate 100000mbit balanced\n  # hostqos " + U2, text)
        self.assertIn(
            "  class hq0 commit 5000mbit max 100000mbit\n    match6 src 2001:db8:20:1::/80"
            "\n  # Default - all remaining traffic gets mapped to default class\n  class default commit 1000mbit max 100000mbit\n",
            text,
        )
        self.assertEqual(ruler.params["enp1"]["intf_max"], 100000 - 1000 - 8000 - 5000)

    def test_nic_default_counts_vlan_device_commits(self):
        """The NIC default commit holds the reserve, VLAN commits and commits of classes on VLAN devices of the NIC; the VLAN device keeps the reserve."""
        ruler = FakeRuler([share(U1, 8000), share(U2, 5000, prefixes=["2001:db8:20:1::/80"], device="sensexrd1")], shaping="egress")
        ruler.activeDeltas = vlanDelta()
        out = blocks(written(ruler))
        self.assertIn("  class default commit 16000mbit max 100000mbit\n", out["enp1 enp1-output"])
        self.assertIn("  class default commit 1000mbit max 100000mbit\n", out["sensexrd1 sensexrd1-output"])

    def test_merged_nic_default_counts_vlan_device_commits(self):
        """The default of an L3 block on the NIC holds the reserve, VLAN commits and commits of classes on VLAN devices of the NIC."""
        shares = [share(U1, 8000), share(U2, 5000, prefixes=["2001:db8:20:1::/80"], device="sensexrd1")]
        out = blocks(written(L3Ruler("privatens", "egress", shares=shares)))
        self.assertIn("  class default commit 16000mbit max 100000mbit\n", out["enp1 enp1-output"])
        self.assertIn("  class default commit 1000mbit max 100000mbit\n", out["sensexrd1 sensexrd1-output"])

    def test_missing_device(self):
        """A class whose device does not exist is left out of fireqos.conf, not charged, and reported activate-error."""
        ruler = FakeRuler([share(U1, 8000), share(U2, 5000, prefixes=["2001:db8:20:1::/80"], device="missing0")], shaping="egress")
        text = written(ruler)
        self.assertNotIn("missing0", text)
        self.assertEqual(ruler.params["enp1"]["intf_max"], 100000 - 1000 - 8000)
        ruler.publishHostQoS(True)
        states = {call.kwargs["data"]["uuid"]: call.kwargs["data"]["uuidstate"] for call in ruler.requestHandler.makeHttpCall.call_args_list}
        self.assertEqual(states, {U1: "activated", U2: "activate-error"})

    def test_unsafe_device(self):
        """Shell text as device name is rejected like any other unsafe field."""
        ruler = FakeRuler([share(device="eth0;reboot"), share(U2, device="sensexrd1")])
        ruler.getParams()
        ruler.addHostQoS()
        self.assertEqual([cls["uri"] for cls in ruler.hostQoS["enp1"]], [U2])


class BudgetTest(unittest.TestCase):
    """addHostQoS budget, scaling and Frontend failures."""

    def test_scale_down(self):
        """Commits that do not fit are scaled to what is left and marked failed."""
        ruler = FakeRuler([share(U1, 60000), share(U2, 60000, prefixes=["2001:db8:10:2::/64"])])
        ruler.getParams()
        ruler.addHostQoS()
        self.assertEqual([cls["commit"] for cls in ruler.hostQoS["enp1"]], [49500, 49500])
        self.assertEqual(ruler.hostQoSFailed, {(U1, "enp1"), (U2, "enp1")})
        self.assertEqual(ruler.params["enp1"]["intf_max"], 0)

    def test_frontend_failure_keeps_previous(self):
        """A Frontend error keeps the previous classes."""
        ruler = FakeRuler([share()])
        ruler.getParams()
        ruler.addHostQoS()
        ruler.getData.side_effect = FailedGetDataFromFE("down")
        ruler.getParams()
        ruler.addHostQoS()
        self.assertEqual([cls["uri"] for cls in ruler.hostQoS["enp1"]], [U1])

    def test_rejects_unsafe_input(self):
        """Unknown interface, shell text in the URI or a prefix, non-numeric rates and missing fields never reach fireqos.conf."""
        bad = [
            share(intf="eth9"),
            share(uri="urn:x\n$(reboot)"),
            share(uri="urn:x;reboot"),
            share(prefixes=["2001:db8:10:1::/64\nreboot"]),
            share(prefixes=["2001:db8:10:1::1/64"]),
            share(commit="1000; reboot"),
            share(commit=0),
            share(prefixes=[]),
            {"uri": U1, "intf": "enp1"},
        ]
        ruler = FakeRuler(bad + [share(U2)])
        ruler.getParams()
        ruler.addHostQoS()
        self.assertEqual([cls["uri"] for cls in ruler.hostQoS["enp1"]], [U2])


class ApplyTest(unittest.TestCase):
    """startqos install, rollback and state reports."""

    def setUp(self):
        """Point FireQOS at a temp config and record the commands it would run."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf = os.path.join(self.tmp.name, "fireqos.conf")
        with open(self.conf, "w", encoding="utf-8") as fd:
            fd.write("# old rules\n")
        self.cmds = []
        patches = [mock.patch.object(QOSModule, "FIREQOS_CONF", self.conf), mock.patch.object(QOSModule, "executeCmd", side_effect=self._cmd)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.failStart = 0

    def _cmd(self, command, _logger):
        """Record commands; fail 'fireqos start' failStart times."""
        self.cmds.append(command)
        if command == "fireqos start" and self.failStart:
            self.failStart -= 1
            raise FailedInterfaceCommand("fireqos: syntax error")
        return True

    @staticmethod
    def posts(ruler):
        """Return the timestates payloads posted."""
        return [call.kwargs["data"] for call in ruler.requestHandler.makeHttpCall.call_args_list]

    def test_install_and_report(self):
        """New rules are installed, FireQOS restarted and the class reported activated."""
        ruler = FakeRuler([share()])
        ruler.startqos()
        with open(self.conf, encoding="utf-8") as fd:
            self.assertEqual(fd.read(), HOSTQOS_ONLY)
        self.assertEqual(self.cmds, ["fireqos clear_all_qos", "fireqos start"])
        self.assertEqual(self.posts(ruler), [{"uuidtype": "hostqos", "uuid": U1, "hostname": "dtn1", "hostport": "enp1", "uuidstate": "activated"}])
        self.assertIn("/deltas/urn%3Aogf%3Anetwork%3Aexample.org%3A2026%3Aservice%2Bhostqos", ruler.requestHandler.makeHttpCall.call_args.args[1])

    def test_no_report_when_unchanged(self):
        """A state the Frontend already has is not reported again."""
        ruler = FakeRuler([share(state="activated")])
        ruler.startqos()
        self.assertEqual(self.posts(ruler), [])

    def test_rollback(self):
        """FireQOS failing on the new rules restores the old file, starts it again, reports activate-error and raises."""
        self.failStart = 1
        ruler = FakeRuler([share()])
        with self.assertRaises(FailedInterfaceCommand):
            ruler.startqos()
        with open(self.conf, encoding="utf-8") as fd:
            self.assertEqual(fd.read(), "# old rules\n")
        self.assertEqual(self.cmds, ["fireqos clear_all_qos", "fireqos start", "fireqos clear_all_qos", "fireqos start"])
        self.assertEqual([post["uuidstate"] for post in self.posts(ruler)], ["activate-error"])

    def test_failed_class_reported(self):
        """A class scaled down because it did not fit is reported activate-error even when FireQOS starts."""
        ruler = FakeRuler([share(U1, 60000), share(U2, 60000, prefixes=["2001:db8:10:2::/64"])])
        ruler.startqos()
        self.assertEqual([post["uuidstate"] for post in self.posts(ruler)], ["activate-error", "activate-error"])

    @staticmethod
    def unchanged(active):
        """Install the rules, then run startqos again with FireQOS active or not; return the ruler, the second new file and the restartQos mock."""
        FakeRuler([share()]).startqos()
        ruler = FakeRuler([share(state="activated")])
        files = []
        orig = ruler.getAllQOSed
        ruler.getAllQOSed = lambda: files.append(orig()) or files[-1]
        ruler.fireqosActive = mock.Mock(return_value=["enp1-output"] if active else [])
        ruler.restartQos = mock.Mock()
        ruler.startqos()
        return ruler, files[0], ruler.restartQos

    def test_equal_rules_inactive_restarts(self):
        """Equal rules while FireQOS has nothing applied restart FireQOS and remove the new file."""
        _ruler, newFile, restart = self.unchanged(active=False)
        restart.assert_called_once_with()
        self.assertFalse(os.path.exists(newFile))

    def test_equal_rules_active_untouched(self):
        """Equal rules while FireQOS is active restart nothing and remove the new file."""
        ruler, newFile, restart = self.unchanged(active=True)
        restart.assert_not_called()
        ruler.fireqosActive.assert_called_once_with()
        self.assertFalse(os.path.exists(newFile))
        with open(self.conf, encoding="utf-8") as fd:
            self.assertEqual(fd.read(), HOSTQOS_ONLY)

    def test_install_failure_publishes_error(self):
        """_installQos raising FailedInterfaceCommand reports the classes not applied and re-raises."""
        ruler = FakeRuler([share()])
        newFile = os.path.join(self.tmp.name, "new.conf")
        with open(newFile, "w", encoding="utf-8") as fd:
            fd.write("# new rules\n")
        ruler.getAllQOSed = mock.Mock(return_value=newFile)
        ruler._installQos = mock.Mock(side_effect=FailedInterfaceCommand("fireqos: syntax error"))
        ruler.publishHostQoS = mock.Mock()
        with self.assertRaisesRegex(FailedInterfaceCommand, "syntax error"):
            ruler.startqos()
        ruler._installQos.assert_called_once_with(newFile)
        ruler.publishHostQoS.assert_called_once_with(False)


FIREQOS_STATE_FILE = """interface_name="enp1-output"
interface_rate="12500000000"
interface_ceil="12500000000"
interface_dev="enp1"
interface_realdev="enp1"
interface_inout="output"
class_1_1_name="TOTAL"
class_1_1_classid="CLASSID"
class_1_11_name="hq0"
class_1_11_classid="1:11"
class_1_11_rate="4000000000"
class_1_11_ceil="12500000000"
class_1_8000_name="default"
class_1_8000_classid="1:8000"
class_1_8000_rate="125000000"
class_1_8000_ceil="12500000000"
$(reboot)
interface_classes='TOTAL|1:1 hq0|1:11 default|1:8000'
"""

TC_JSON = (
    '[{"class":"htb","handle":"1:1","stats":{"bytes":300,"packets":3,"drops":0,"overlimits":0,"requeues":0}},'
    '{"class":"htb","handle":"1:11","stats":{"bytes":200,"packets":2,"drops":1,"overlimits":5,"requeues":0}},'
    '{"class":"htb","handle":"1:8000","stats":{"bytes":100,"packets":1,"drops":0,"overlimits":0,"requeues":2}},'
    '{"class":"htb","handle":"1:12","stats":{"bytes":50,"packets":1,"drops":0,"overlimits":0,"requeues":0}}]'
)


class StatsTest(unittest.TestCase):
    """FireQOS class counters read from the FireQOS state files and tc, and uploaded to the Frontend."""

    def setUp(self):
        """Write FireQOS state files to a temp directory and record the commands run."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with open(os.path.join(self.tmp.name, "enp1-output.conf"), "w", encoding="utf-8") as fd:
            fd.write(FIREQOS_STATE_FILE)
        with open(os.path.join(self.tmp.name, "evil-output.conf"), "w", encoding="utf-8") as fd:
            fd.write('interface_name="evil-output"\ninterface_realdev="enp1;reboot"\ninterface_classes=\'TOTAL|1:1\'\n')
        self.commands = []
        patches = [mock.patch.object(QOSModule, "FIREQOS_STATE", self.tmp.name), mock.patch.object(QOSModule, "externalCommand", side_effect=self._run)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.ruler = FakeRuler([])
        self.ruler.hostQoS = {"enp1": [share()]}

    def _run(self, command):
        """Fake tc."""
        self.commands.append(command)
        return TC_JSON, ""

    def test_classes(self):
        """Every class of the FireQOS block with its counters, rates in Mbit/s and the URI of hq classes; the state file with shell text is skipped."""
        out = self.ruler.qosStats()
        self.assertEqual(self.commands, ["tc -j -s class show dev enp1"])
        self.assertEqual(
            [(c["name"], c["classid"], c["commit_mbit"], c["max_mbit"], c["bytes"], c["uri"]) for c in out],
            [
                ("TOTAL", "1:1", 100000, 100000, 300, None),
                ("hq0", "1:11", 32000, 100000, 200, U1),
                ("default", "1:8000", 1000, 100000, 100, None),
            ],
        )
        self.assertEqual(
            {key: out[1][key] for key in ("interface", "device", "direction", "drops", "overlimits", "requeues")},
            {"interface": "enp1-output", "device": "enp1", "direction": "output", "drops": 1, "overlimits": 5, "requeues": 0},
        )

    def uris(self, name, dev, classes):
        """Add a FireQOS state file for block name on dev and return {class name: uri} of that block."""
        with open(os.path.join(self.tmp.name, f"{name}.conf"), "w", encoding="utf-8") as fd:
            fd.write(f'interface_name="{name}"\ninterface_realdev="{dev}"\ninterface_inout="output"\ninterface_classes=\'{classes}\'\n')
        return {c["name"]: c["uri"] for c in self.ruler.qosStats() if c["interface"] == name}

    def test_vlan_device_uris(self):
        """hq classes of a block on a VLAN device map to the classes leaving through that device."""
        self.ruler.hostQoS = {"enp1": [share(U1), share(U2, device="sensexrd1")]}
        self.assertEqual(self.uris("sensexrd1-output", "sensexrd1", "hq0|1:11 default|1:8000"), {"hq0": U2, "default": None})

    def test_merged_block_uris(self):
        """hq classes of an L3 block map to the host QoS classes merged into it; L3 classes have no host QoS URI."""
        self.ruler.hostQoS = {"enp1": [share(U1, device="vlan.3000")]}
        self.assertEqual(self.uris("vlan.3000-output", "vlan.3000", "hq0|1:11 priority0|1:12 default|1:8000"), {"hq0": U1, "priority0": None, "default": None})

    def test_upload(self):
        """The counters go to PUT /frontend/qosstats/<host> with the read time."""
        with mock.patch.object(QOSModule, "getUTCnow", return_value=1798000000):
            self.ruler.reportQoSStats()
        call = self.ruler.requestHandler.makeHttpCall.call_args
        self.assertEqual(call.args[:2], ("PUT", f"/api/{SITE}/frontend/qosstats/dtn1"))
        self.assertEqual((call.kwargs["data"]["time"], len(call.kwargs["data"]["classes"])), (1798000000, 3))

    def test_tc_missing(self):
        """Without tc the Ruler logs a warning and uploads nothing."""
        with mock.patch.object(QOSModule, "externalCommand", side_effect=FileNotFoundError("tc")):
            self.ruler.reportQoSStats()
        self.ruler.requestHandler.makeHttpCall.assert_not_called()


if __name__ == "__main__":
    unittest.main()
