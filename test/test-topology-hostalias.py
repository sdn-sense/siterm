"""Unit tests for WAN peers built from host isAlias interfaces that no switch reported.

Runs Topology.gettopology and buildGraph against stub database and file objects; no SiteFE instance, config or database required.
"""

import os
import tempfile
import unittest
from unittest import mock

with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    ):
        from SiteFE.SNMPMonitoring.snmpmon import Topology
        from SiteRMLibs.TopologyGraph import buildGraph

# pylint: disable=protected-access

ALIAS = "urn:ogf:network:al2s.example.edu:2023:node+core1.alba:port+HundredGigE0_0_0_%s"
LOCAL = "urn:ogf:network:local.io:2023:s0:port1"
SWITCH_MAC = "cc:dd:ee:ff:00:01"


class StubConfig(dict):
    """Config with the few accessors Topology uses."""

    @staticmethod
    def has_option(section, option):
        """True for the one option Topology asks the config for."""
        return section == "general" and option == "sitename"

    def get(self, section, option=None):
        """Return the sitename, or the section as a plain dict."""
        return "T0_TEST" if option == "sitename" else dict.get(self, section)


def _host(name, lldp, runtime=None, **intfs):
    """Build one host-info fixture with configured and runtime aliases."""
    config = {"agent": {"hostname": name, "interfaces": [*intfs, *(runtime or {})]}, **{intf: {"isAlias": alias} for intf, alias in intfs.items()}}
    speeds = {intf: {"bwParams": {"portSpeed": 100000}} for intf in [*intfs, *(runtime or {})]}
    for intf, alias in (runtime or {}).items():
        speeds[intf]["isAlias"] = alias
    return {"Summary": {"config": config}, "NetInfo": {"interfaces": speeds, "lldp": lldp}}


def _lldp(*pairs):
    """Build LLDP entries for interface/MAC pairs."""
    return {intf: {"remote_chassis_id": mac, "remote_port_id": "Eth1", "speed": 100000} for intf, mac in pairs}


HOSTS = {
    "alba": _host("alba", _lldp(("e0", "aa:bb:cc:00:00:01"), ("e1", "aa:bb:cc:00:00:01")), e0=ALIAS % 26, e1=ALIAS % 27),
    "behind": _host("behind", _lldp(("e0", SWITCH_MAC)), e0=ALIAS % 30),
    "internal": _host("internal", _lldp(("e0", "aa:bb:cc:00:00:02")), e0=LOCAL),
    "plain": _host("plain", _lldp(("e0", "aa:bb:cc:00:00:03")), e0=""),
    "kube": _host("kube", {}, runtime={"e0": "uhnet.net:2021:hawaii-scidmz:kube"}),
    "cabled": _host("cabled", _lldp(("e0", "aa:bb:cc:00:00:04"))),
}
HOSTS["cabled"]["Summary"]["config"].update({"e0": {"switch": "s0", "port": "1_2"}, "agent": {"hostname": "cabled", "interfaces": ["e0"]}})


class StubDB:  # pylint: disable=too-few-public-methods
    """Switch and host rows as the SiteFE database returns them."""

    @staticmethod
    def get(table, **_kwargs):
        """Return the switch row, or one host row per host."""
        if table == "switch":
            facts = {"ansible_net_info": {"macs": [SWITCH_MAC]}, "ansible_net_lldp": {}, "ansible_net_interfaces": {}}
            return [{"device": "s0", "output": {"event_data": {"res": {"ansible_facts": facts}}}, "updatedate": 1}]
        return [{"hostinfo": name} for name in HOSTS]


class StubDir:
    """File helper that serves HOSTS and records what is written."""

    def __init__(self):
        self.written = {}

    @staticmethod
    def getFileContentAsJson(name):
        """Return the host info the stub database points at."""
        return HOSTS[name]

    def dumpFileContentAsJson(self, _fname, content):
        """Keep the written topology so the test can read it back."""
        self.written = content


def _topology():
    """Run the real topology builder against the test fixtures."""
    topo = Topology.__new__(Topology)
    topo.config = StubConfig({"MAIN": {"T0_TEST": {"domain": "local.io", "switch": ["s0"]}, "s0": {"ports": {"1_1": {"capacity": 100000}}}}})
    topo.sitename = "T0_TEST"
    topo.dbI = StubDB()
    topo.diragent = StubDir()
    topo.topodir = "/unused"
    topo.gettopology()
    return topo.diragent.written


class HostAliasLinksTest(unittest.TestCase):
    """Hosts whose neighbour no known switch owns draw their isAlias as one WAN peer per alias domain."""

    def setUp(self):
        """Build the topology once for every test."""
        with mock.patch("builtins.print"):
            self.out = _topology()

    def test_one_peer_per_domain_with_every_unlinked_interface(self):
        """One WAN peer per alias domain, carrying every interface the host could not place."""
        peers = {name: entry for name, entry in self.out.items() if entry["DeviceInfo"]["type"] == "cloud"}
        self.assertEqual(sorted(peers), ["al2s.example.edu", "uhnet.net"])
        self.assertEqual(
            peers["al2s.example.edu"]["topo"],
            {
                "core1.alba:HundredGigE0_0_0_26": {"device": "alba", "port": {"isAlias": ALIAS % 26}, "localport": "e0", "bandwidth": 100000},
                "core1.alba:HundredGigE0_0_0_27": {"device": "alba", "port": {"isAlias": ALIAS % 27}, "localport": "e1", "bandwidth": 100000},
            },
        )

    def test_switch_matched_and_internal_hosts_get_no_peer(self):
        """A host LLDP matched to a known switch, and one whose alias is local, get no peer of their own."""
        self.assertEqual(self.out["behind"]["topo"]["e0"]["device"], "s0")
        linked = {link["device"] for entry in self.out.values() if entry["DeviceInfo"]["type"] == "cloud" for link in entry["topo"].values()}
        self.assertEqual(linked, {"alba", "kube"})

    def test_runtime_alias_without_urn_prefix_names_the_domain(self):
        """An alias the agent merged in at runtime names its domain, with or without the urn:ogf:network: prefix."""
        self.assertEqual(self.out["uhnet.net"]["topo"], {"hawaii-scidmz:kube": {"device": "kube", "port": {"isAlias": "uhnet.net:2021:hawaii-scidmz:kube"}, "localport": "e0", "bandwidth": 100000}})

    def test_configured_switch_port_links_a_host_whose_lldp_matched_nothing(self):
        """A host whose LLDP neighbour is unknown still uses its configured switch and port."""
        self.assertEqual(self.out["cabled"]["topo"]["e0"]["device"], "s0")
        self.assertEqual(self.out["cabled"]["topo"]["e0"]["port"], "1_2")

    def test_placeholder_switch_and_lan_hidden_only_when_alone(self):
        """A switch whose only link is its own unused-port stub is hidden with the stub, unless it would empty the graph."""
        graph = buildGraph(self.out, "T0_TEST")
        self.assertIn("s0", {node["id"] for node in graph["nodes"]})
        idle = {name: entry for name, entry in self.out.items() if entry["DeviceInfo"]["type"] in ("switch", "lan")}
        idle["lan-s0"] = {"topo": {"1_1": {"device": "s0", "port": {}, "localport": "1_1", "bandwidth": 0}}, "DeviceInfo": {"type": "lan", "name": "lan-s0"}}
        placeholders = {"s0": self.out["s0"], "lan-s0": idle["lan-s0"], "host": {"topo": {}, "DeviceInfo": {"type": "server", "name": "host"}}}
        self.assertEqual({node["id"] for node in buildGraph(placeholders, "T0_TEST")["nodes"]}, {"host"})

    def test_graph_joins_host_to_peer_with_both_links(self):
        """The graph joins the host to its peer with one edge carrying both interfaces."""
        graph = buildGraph(self.out, "T0_TEST")
        edges = [edge for edge in graph["edges"] if "alba" in (edge["source"], edge["target"])]
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertEqual({edge["source"], edge["target"]}, {"al2s.example.edu", "alba"})
        self.assertEqual(len(edge["ports"]), 2)
        self.assertEqual(edge["scope"], "interdomain")


if __name__ == "__main__":
    unittest.main()
