"""Unit tests for SiteRM Agent components: routing rules, Ruler comparison, VInterfaces, NetInfo, KubeInfo, RapidPing and host helpers.

No SiteFE instance, config, or database required.
"""

import contextlib
import io
import ipaddress
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

# Agent modules pull in GitConfig/MainUtilities, which read the startup config at import; stub them.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    ):
        from SiteRMAgent.Debugger.BackgroundRuns.RapidPing import RapidPing
        from SiteRMAgent.RecurringActions.Plugins.KubeInfo import KubeInfo
        from SiteRMAgent.RecurringActions.Plugins.NetInfo import (
            NetInfo,
            expand_ipv6,
            ipv6_netmask_to_prefix_length,
        )
        from SiteRMAgent.Ruler.Components.QOS import QOS
        from SiteRMAgent.Ruler.Components.Routing import Routing, Rules
        from SiteRMAgent.Ruler.Components.VInterfaces import (
            VInterfaces,
            getDefaultMTU,
            getDefaultTXQ,
        )
        from SiteRMAgent.Ruler.Ruler import Ruler
        from SiteRMLibs.ipaddr import getInterfaceIP, getInterfaceSpeed
        from SiteRMLibs.MainUtilities import getArpVals

# pylint: disable=protected-access

HOST = "host1"
NETINFO = "SiteRMAgent.RecurringActions.Plugins.NetInfo"
VINTF = "SiteRMAgent.Ruler.Components.VInterfaces"

# `ip -6 rule` output from issue #877, including a "to" rule and "proto static" suffixes.
IP6_RULES = """0:\tfrom all lookup local
999:\tfrom all to 2001:48d0:3001:111::/64 lookup 101
1000:\tfrom 2600:900:6:1122:f0::7 lookup 102 proto static
1000:\tfrom 2600:900:6:1121:f0::7 lookup 101 proto static
1000:\tfrom 2600:900:6:1120:f0::7 lookup 100 proto static
32766:\tfrom all lookup main
"""


class FakeConfig:
    """Minimal stand-in for the agent GitConfig object."""

    def __init__(self, data):
        """Store the MAIN section the fake config serves."""
        self.data = data
        self.config = {"MAIN": data}

    def get(self, section, option):
        """Return a configured value."""
        return self.data[section][option]

    def has_section(self, section):
        """True if section exists."""
        return section in self.data

    def has_option(self, section, option):
        """True if option exists in section."""
        return option in self.data.get(section, {})

    def getboolean(self, section, option):
        """Return a configured value as bool."""
        return bool(self.data[section][option])


def _overlaps(iprange, _iptype):
    """findOverlapsRange stand-in: anything inside 2001:db8::/64 belongs to that range."""
    if iprange == "all":
        return None, None
    if ipaddress.ip_network(iprange, strict=False).subnet_of(ipaddress.ip_network("2001:db8::/64")):
        return "2001:db8::/64", None
    return None, None


def _popen(out, returncode=0):
    """Popen-like object for externalCommand(..., False)."""
    return SimpleNamespace(communicate=lambda: (out, ""), returncode=returncode)


class RoutingRulesTest(unittest.TestCase):
    """Rules keeps per-rule lists aligned and ip rule output parses once per line."""

    # Known bug at HEAD: _add_iprange appends twice for "all" and CIDR rules (3 rules -> 5 rule_ip_table entries). Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_iprange_table_aligned_with_rules(self):
        """rule_ip_table has one entry per rule and lookup_iprange finds the matching rule (#877, fa52001)."""
        rules = Rules(SimpleNamespace(findOverlapsRange=_overlaps))
        rules.add_rule("0", "all", None, "local")
        rules.add_rule("100", "2001:db8::5/128", None, "101")
        rules.add_rule("200", "2001:db8::7", None, "102")
        self.assertEqual(len(rules.rule_ip_table), len(rules.rule_id))
        self.assertIn(["200", "2001:db8::7", None, "102"], rules.lookup_iprange("2001:db8::7"))

    def test_refresh_rule_list_parses_each_line_once(self):
        """`ip -6 rule list` lines, with and without "proto static" suffix, become exactly one rule each (#877, fa52001)."""
        routing = Routing.__new__(Routing)
        routing.rules = Rules(SimpleNamespace(findOverlapsRange=lambda *_args: (None, None)))
        with mock.patch("SiteRMAgent.Ruler.Components.Routing.externalCommand", return_value=_popen(IP6_RULES)):
            routing._refreshRuleList()
        self.assertEqual(routing.rules.rule_id, ["0", "999", "1000", "1000", "1000", "32766"])
        self.assertEqual(routing.rules.rule_lookup, ["local", "101", "102", "101", "100", "main"])
        self.assertEqual(routing.rules.rule_to, [None, "2001:48d0:3001:111::/64", None, None, None, None])
        self.assertEqual(routing.rules.lookup_from_lookup("2600:900:6:1121:f0::7", "101"), [["1000", "2600:900:6:1121:f0::7", None, "101"]])


class RulerComparisonTest(unittest.TestCase):
    """activeComparison only touches changed resources; activeEnsure activates current ones."""

    @staticmethod
    def _ruler():
        """Ruler with only the state activeComparison/activeEnsure need."""
        ruler = Ruler.__new__(Ruler)
        ruler.logger = mock.MagicMock()
        ruler.hostname = HOST
        return ruler

    def test_rst_only_changed_uuid_terminated(self):
        """rst: unchanged uuid is left alone, changed or removed uuid is terminated with old params (#375, 1a5e712)."""
        ruler = self._ruler()
        ruler.activeNow = {"k": {"u1": {"a": 1}, "u2": {"b": 1}, "u3": {"c": 1}}}
        ruler.activeNew = {"k": {"u1": {"a": 1}, "u2": {"b": 2}}}
        act = mock.MagicMock()
        ruler.activeComparison("rst", act)
        self.assertCountEqual(act.terminate.call_args_list, [mock.call({"b": 1}, "u2"), mock.call({"c": 1}, "u3")])
        act.modify.assert_not_called()

    def test_vsw_same_changed_missing(self):
        """vsw: same -> nothing, changed -> modify(old, new), missing from FE -> terminate (#375, 1a5e712)."""
        ruler = self._ruler()
        ruler.activeDeltas = {"output": {"vsw": {"u1": {HOST: "A"}, "u2": {HOST: "B"}, "u3": {HOST: "C"}, "u4": {"other": "D"}}}}
        ruler.activeFromFE = {"output": {"vsw": {"u1": {HOST: "A"}, "u2": {HOST: "B2"}}}}
        act = mock.MagicMock()
        with mock.patch.object(Ruler, "_started", return_value=True):
            ruler.activeComparison("vsw", act)
        act.modify.assert_called_once_with("B", "B2", "u2")
        act.terminate.assert_called_once_with("C", "u3")

    def test_vsw_not_started_skipped(self):
        """vsw: a resource whose start time is in the future is not terminated (#375, 1a5e712)."""
        ruler = self._ruler()
        ruler.activeDeltas = {"output": {"vsw": {"u1": {HOST: "A"}}}}
        ruler.activeFromFE = {"output": {"vsw": {}}}
        act = mock.MagicMock()
        with mock.patch.object(Ruler, "_started", return_value=False):
            ruler.activeComparison("vsw", act)
        act.terminate.assert_not_called()

    def test_ensure_activates(self):
        """activeEnsure activates every rst uuid and started vsw entries for this host (#375, 1a5e712)."""
        ruler = self._ruler()
        ruler.activeNew = {"k": {"u1": {"a": 1}, "u2": {"b": 2}}}
        ruler.activeFromFE = {"output": {"vsw": {"u1": {HOST: "A"}, "u2": {HOST: "B"}, "u3": {"other": "C"}}}}
        act = mock.MagicMock()
        ruler.activeEnsure("rst", act)
        self.assertCountEqual(act.activate.call_args_list, [mock.call({"a": 1}, "u1"), mock.call({"b": 2}, "u2")])
        act = mock.MagicMock()
        with mock.patch.object(Ruler, "checkIfStarted", side_effect=lambda vals: vals[HOST] == "A"):
            ruler.activeEnsure("vsw", act)
        act.activate.assert_called_once_with("A", "u1")


class QOSOvercommitTest(unittest.TestCase):
    """allowOvercommit decides whether a class max is the request or the whole interface."""

    def test_overcommit(self):
        """Unset or true -> totalRate; false -> reqRate (#359, 2c986be; #279, 259c0e0)."""
        for section, expected in (({}, 10000), ({"allowOvercommit": True}, 10000), ({"allowOvercommit": False}, 2000)):
            with self.subTest(section=section):
                qos = QOS.__new__(QOS)
                qos.config = FakeConfig({"eth0": section})
                self.assertEqual(qos._overcommitCheck("eth0", 2000, 10000), expected)


class VInterfacesTest(unittest.TestCase):
    """VLAN list building and teardown on the host."""

    @staticmethod
    def _vintf():
        """VInterfaces with a mock logger and no host access."""
        vintf = VInterfaces.__new__(VInterfaces)
        vintf.hostname = HOST
        vintf.sitename = "T0_TEST"
        vintf.config = FakeConfig({"agent": {"defaultMTU": 9000, "defaultTXQueuelen": 10000}})
        vintf.logger = mock.MagicMock()
        vintf.requestHandler = mock.MagicMock()
        return vintf

    def test_terminate_runs_down_and_delete_even_on_failure(self):
        """Teardown runs link down and link delete even if commands fail, with no ifb cleanup (#437, #442, 4d03252)."""
        vintf = self._vintf()
        params = {"ens2f0": {"hasLabel": {"value": 3611}}}
        with mock.patch(f"{VINTF}.getInterfaces", return_value=["vlan.3611"]), mock.patch(f"{VINTF}.execute", return_value=False) as execute:
            vlans = vintf.terminate(params, "uuid1")
        commands = [call.args[0] for call in execute.call_args_list]
        self.assertEqual(commands, ["ip link set dev vlan.3611 down", "ip link delete dev vlan.3611"])
        self.assertEqual([vlan["vlan"] for vlan in vlans], [3611])

    def test_getvlanlist_skips(self):
        """Empty hasLabel, host:port uri and host:port:vlanport+N uri are skipped (#664, 5b49ab6; #702, f64512d)."""
        vintf = self._vintf()
        params = {
            "eth0": {"uri": f"urn:ogf:network:x.org:2020:{HOST}:eth0", "hasLabel": {"value": 3612}},
            "eth1": {"hasLabel": {}},
            "eth2": {"uri": f"urn:ogf:network:x.org:2020:{HOST}:eth2:vlanport+3611", "hasLabel": {"value": 3611}},
            "eth3": {"hasLabel": {"value": 3610}, "hasNetworkAddress": {"ipv4-address": {"value": "10.0.0.1/24"}}},
        }
        vlans = vintf._getvlanlist(params)
        self.assertEqual(vlans, [{"destport": "eth3", "vlan": 3610, "ip": "10.0.0.1/24", "ipv6": "", "mtu": 9000, "txqueuelen": 10000}])

    def test_default_mtu_txq_fallback(self):
        """MTU/txqueuelen fall back to 1500/1000 when the master interface cannot be read (#484, a2503e4)."""
        config = FakeConfig({"agent": {}})
        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch(f"{VINTF}.getIfAddrStats", return_value=({}, {})):
                self.assertEqual(getDefaultMTU(config, "eth0"), 1500)
            with mock.patch(f"{VINTF}.getIfAddrStats", return_value=({}, {"eth0": SimpleNamespace(mtu=9000)})):
                self.assertEqual(getDefaultMTU(config, "eth0"), 9000)
            with mock.patch(f"{VINTF}.getInterfaceTxQueueLen", side_effect=IndexError("no output")):
                self.assertEqual(getDefaultTXQ(config, "eth0"), 1000)


class NetInfoVlanTest(unittest.TestCase):
    """VLAN id detection from names and /proc/net/vlan/config."""

    def test_getvlanid(self):
        """VLAN id comes from privVlans first, then from name.vlanid, else None (#392, #394, 6326801)."""
        priv = {"vlan3600": {"vlanid": 3600}}
        for nic, expected in (
            ("vlan3600", 3600),
            ("ens2f0.3601", 3601),
            ("vlan.3611", 3611),
            ("eth0", None),
            ("a.b", None),
            ("a.b.c", None),
            ("eth0.abc", None),
        ):
            with self.subTest(nic=nic):
                self.assertEqual(NetInfo.getVlanID(nic, priv), expected)

    def test_getvlans(self):
        """/proc/net/vlan/config parses name, id and master; header and bad id lines are skipped (#392, #394, 6326801)."""
        content = "VLAN Dev name    | VLAN ID\nName-Type: VLAN_NAME_TYPE_RAW_PLUS_VID_NO_PAD\nvlan.3600      | 3600  | ens2f0\nvlan.bad       | abc  | ens2f0\n"
        netinfo = NetInfo.__new__(NetInfo)
        netinfo.logger = mock.MagicMock()
        with mock.patch(f"{NETINFO}.os.path.isfile", return_value=True), mock.patch("builtins.open", mock.mock_open(read_data=content)):
            self.assertEqual(netinfo.getvlans(), {"vlan.3600": {"vlanid": 3600, "master": "ens2f0"}})
        with mock.patch(f"{NETINFO}.os.path.isfile", return_value=False):
            self.assertEqual(netinfo.getvlans(), {})


class NetInfoNetmaskTest(unittest.TestCase):
    """IPv6 netmask to prefix length conversion."""

    def test_prefix_length(self):
        """IPv6 masks become prefix lengths; empty, None and IPv4 masks pass through (#598, 11e26d8)."""
        for mask, expected in (
            ("ffff:ffff:ffff:ffff::", 64),
            ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 128),
            ("ffff:ffff:ffff:ff00::", 56),
            ("", ""),
            (None, None),
            ("255.255.255.0", "255.255.255.0"),
        ):
            with self.subTest(mask=mask):
                self.assertEqual(ipv6_netmask_to_prefix_length(mask), expected)

    # Known bug at HEAD: expand_ipv6("ffff:ffff:ffff:ffff::") returns 10 groups (trailing "::" splits into two empty parts). Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_expand_ipv6_full_form(self):
        """expand_ipv6 returns the 8-group full form (#598, 11e26d8)."""
        self.assertEqual(expand_ipv6("ffff:ffff:ffff:ffff::"), "ffff:ffff:ffff:ffff:0000:0000:0000:0000")


class NetInfoConfigTest(unittest.TestCase):
    """Interface info built from the agent config."""

    @staticmethod
    def _netinfo(intfconf):
        """NetInfo wired to a fake config for one interface."""
        netinfo = NetInfo.__new__(NetInfo)
        netinfo.logger = mock.MagicMock()
        base = {"vlan_range": "3600-3601", "vlan_range_list": [3600, 3601], "shared": False, "bwParams": {}}
        base.update(intfconf)
        netinfo.config = FakeConfig({"agent": {"interfaces": ["eth0"], "hostname": HOST}, "eth0": base})
        return netinfo

    def _getconfig(self, netinfo, speed=10000):
        """Run _getconfig at the given port speed and return the eth0 entry."""
        with mock.patch(f"{NETINFO}.getInterfaceSpeed", return_value=speed), mock.patch.object(NetInfo, "bwCalculatereservableServer", return_value=0):
            return netinfo._getconfig()["eth0"]

    def test_switch_port_from_isalias(self):
        """Switch and port come from isAlias when not set explicitly (#943, c03a670)."""
        out = self._getconfig(self._netinfo({"isAlias": "urn:ogf:network:site:2020:sw1:Ethernet1/1"}))
        self.assertEqual(out["switch"], "sw1")
        self.assertEqual(out["switch_port"], "Ethernet1-1")

    def test_maximum_capacity_reserved_subtracted(self):
        """maximumCapacity is port speed minus reservedCapacity (#663, 4b61560)."""
        out = self._getconfig(self._netinfo({"bwParams": {"reservedCapacity": 1000}}), speed=25000)
        self.assertEqual(out["bwParams"]["portSpeed"], 25000)
        self.assertEqual(out["bwParams"]["maximumCapacity"], 24000)

    # Known bug at HEAD: reservedCapacity 2000 on a 1000 Mb/s port gives maximumCapacity -1000 (clamp from 4b61560 was lost). Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_maximum_capacity_not_negative(self):
        """maximumCapacity is clamped to 0 when reservedCapacity exceeds port speed (#663, 4b61560)."""
        out = self._getconfig(self._netinfo({"bwParams": {"reservedCapacity": 2000}}), speed=1000)
        self.assertGreaterEqual(out["bwParams"]["maximumCapacity"], 0)


class NetInfoPostProcessTest(unittest.TestCase):
    """Warnings raised by NetInfo.postProcess."""

    @staticmethod
    def _netinfo():
        """NetInfo with a mock logger and empty error counters."""
        netinfo = NetInfo.__new__(NetInfo)
        netinfo.logger = mock.MagicMock()
        netinfo.config = FakeConfig({"agent": {"hostname": HOST}})
        netinfo.warningscounters = {}
        netinfo.errors = []
        netinfo.runcount = 0
        netinfo.skipactivecheck = False
        netinfo.activeDeltas = {}
        return netinfo

    def test_error_reported_after_five(self):
        """An error is only reported once it was seen 5 times (#758, 6b1980c)."""
        netinfo = self._netinfo()
        for _ in range(4):
            netinfo.addError("err")
        self.assertEqual(netinfo.errors, [])
        netinfo.addError("err")
        self.assertEqual(netinfo.errors, ["err"])

    def test_postprocess_keeps_vlan_range_list(self):
        """postProcess does not remove used vlans from the reported vlan_range_list (#763)."""
        netinfo = self._netinfo()
        intf = {
            "switch_port": "Ethernet1-1",
            "switch": "sw1",
            "bwParams": {"reservableCapacity": 1000},
            "vlan_range_list": [3600, 3601],
            "vlans": {"vlan.3600": {"vlanid": 3600}},
        }
        data = {"NetInfo": {"interfaces": {"eth0": intf}}}

        def _active():
            """Active deltas that use VLAN 3600 on this host."""
            netinfo.activeDeltas = {"output": {"usedVLANs": {"deltas": {HOST: [3600]}}}}

        with mock.patch.object(netinfo, "_getActive", side_effect=_active):
            out, errmsg = netinfo.postProcess(data)
        self.assertEqual(out["NetInfo"]["interfaces"]["eth0"]["vlan_range_list"], [3600, 3601])
        self.assertEqual(errmsg, "")


class KubeInfoTest(unittest.TestCase):
    """isAlias read from Kubernetes node labels."""

    def test_isalias_label_decoded(self):
        """Label value uses "--" for ":" and "---" for "+" and is decoded back (#679, 26cc0e8)."""
        kube = KubeInfo.__new__(KubeInfo)
        kube.hostname = HOST
        kube.failedLabels = {}
        kube.allLabels = {}
        kube.config = FakeConfig({"agent": {"interfaces": ["eth0"]}, "eth0": {"kubeLabels": {"isAlias": "sense.isalias"}}})

        def _labels(_hostname):
            """Fill allLabels as the Kubernetes API would."""
            kube.allLabels = {"sense.isalias.eth0": "urn--ogf--network--x.org--2020--sw1--Eth1-1---conn"}

        with mock.patch.object(kube, "_getAllLabels", side_effect=_labels):
            out = kube.get()
        self.assertEqual(out["isAlias"], {"eth0": "urn:ogf:network:x.org:2020:sw1:Eth1-1+conn"})


class HostHelpersTest(unittest.TestCase):
    """Interface speed, interface IPs and neighbour table parsing."""

    def _speed(self, slaves, speeds):
        """getInterfaceSpeed with bonding/slaves content (None = no file) and per-slave speed output (Exception = failure)."""

        def _cmd(command):
            """Return or raise the canned result for the interface in the command path."""
            val = speeds[command.split("/")[4]]
            if isinstance(val, Exception):
                raise val
            return val, ""

        opener = mock.mock_open(read_data=slaves) if slaves is not None else mock.Mock(side_effect=FileNotFoundError)
        with (
            mock.patch("builtins.open", opener),
            mock.patch("SiteRMLibs.ipaddr.externalCommand", side_effect=_cmd),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return getInterfaceSpeed("bond0")

    def test_interface_speed(self):
        """Bond speed is the sum of slave speeds; -1 and failures are skipped; nothing known -> 10000 (#936, 8950c6e; #495, #498)."""
        for name, slaves, speeds, expected in (
            ("bond", "ens1 ens2\n", {"ens1": "25000\n", "ens2": "25000\n"}, 50000),
            ("unknown slave", "ens1 ens2\n", {"ens1": "25000\n", "ens2": "-1\n"}, 25000),
            ("no bond", None, {"bond0": "100000\n"}, 100000),
            ("all fail", "ens1 ens2\n", {"ens1": OSError("x"), "ens2": "garbage\n"}, 10000),
        ):
            with self.subTest(name=name):
                self.assertEqual(self._speed(slaves, speeds), expected)

    def test_interface_ip_missing_interface(self):
        """Unknown interface returns {} instead of raising (#435, 3f159fc)."""
        with mock.patch("SiteRMLibs.ipaddr.netifaces.ifaddresses", side_effect=ValueError("no such interface")):
            self.assertEqual(getInterfaceIP("vlan.9999"), {})

    def test_arp_vals(self):
        """`ip neigh` lines parse into IP/device/MAC/state; lines without lladdr are skipped (#608, #610, cafbc96)."""
        neigh = "fe80::1 dev eth0 lladdr 00:0f:5a:3b:0a:f4 router REACHABLE\n10.0.0.5 dev eth0 FAILED\n10.0.0.6 dev vlan.3600 lladdr aa:bb:cc:dd:ee:ff STALE\n\n"
        with mock.patch("SiteRMLibs.MainUtilities.externalCommand", return_value=(neigh, "")):
            out = list(getArpVals())
        self.assertEqual(
            out,
            [
                {"IPaddress": "fe80::1", "Device": "eth0", "HWaddress": "00:0f:5a:3b:0a:f4", "Flags": "REACHABLE"},
                {"IPaddress": "10.0.0.6", "Device": "vlan.3600", "HWaddress": "aa:bb:cc:dd:ee:ff", "Flags": "STALE"},
            ],
        )


class RapidPingTest(unittest.TestCase):
    """RapidPing command building."""

    @staticmethod
    def _run(requestdict, interfaces=()):
        """Run RapidPing.main with commands patched and return the command mock."""
        ping = RapidPing.__new__(RapidPing)
        ping.requestdict = requestdict
        ping.outfiles = {"stdout": "out", "stderr": "err"}
        ping.jsonout = {}
        with (
            mock.patch.object(RapidPing, "logMessage"),
            mock.patch("SiteRMAgent.Debugger.BackgroundRuns.RapidPing.getInterfaces", return_value=list(interfaces)),
            mock.patch("SiteRMAgent.Debugger.BackgroundRuns.RapidPing.externalCommandStdOutErr") as run,
        ):
            ping.main()
        return run

    def test_target_netmask_stripped(self):
        """Target given with a netmask is pinged without it (#576, #583, f93dd92)."""
        run = self._run({"ip": "10.251.87.141/30", "time": 5, "packetsize": 56})
        command = run.call_args.args[0]
        self.assertIn(" 10.251.87.141 ", command)
        self.assertNotIn("/30", command)

    def test_unknown_interface_not_run(self):
        """Ping is not started when the requested interface is not on the host (#576, #583, f93dd92)."""
        run = self._run({"ip": "10.0.0.1", "time": 5, "packetsize": 56, "interface": "vlan.3600"}, interfaces=["eth0"])
        run.assert_not_called()
        run = self._run({"ip": "10.0.0.1", "time": 5, "packetsize": 56, "interface": "vlan.3600"}, interfaces=["vlan.3600"])
        self.assertTrue(run.call_args.args[0].endswith(" -I vlan.3600"))


if __name__ == "__main__":
    unittest.main()
