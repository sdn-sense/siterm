"""Unit tests for ProvisioningService running-vs-new config diffing (BGP, VLAN) and apply state reporting.

No SiteFE instance, config, or database required.
"""

import os
import tempfile
import unittest
from unittest import mock

# provisioningService pulls Backends and the startup config, Git config and DB at import; stub them.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    ):
        from SiteFE.ProvisioningService.modules import RoutingService as rsmod
        from SiteFE.ProvisioningService.modules import VirtualSwitchingService as vswmod
        from SiteFE.ProvisioningService.provisioningService import ProvisioningService
        from SiteRMLibs.MainUtilities import generateMD5

# pylint: disable=protected-access

RSTURN = "urn:ogf:network:sense-site:2024:service+rst-ipv6:table+287df8cb-0c4b-4a8d-9a35-36a9d5a6c0bb:route+wan-1"


def _routing():
    """RoutingService with only the attributes the rst builders need."""
    obj = rsmod.RoutingService.__new__(rsmod.RoutingService)
    obj.yamlconfuuid = {}
    obj.acttype = "rst"
    obj.connID = "c"
    obj.getConfigValue = lambda _host, _key: ""
    obj.checkIfStarted = lambda _conf: True
    return obj


def _vsw(ansparams=None):
    """VirtualSwitchingService with only the attributes the vsw builders need."""
    obj = vswmod.VirtualSwitchingService.__new__(vswmod.VirtualSwitchingService)
    obj.yamlconfuuid = {}
    obj.acttype = "vsw"
    obj.connID = "u1"
    obj.switch = mock.MagicMock()
    obj.switch.getAnsibleParams.return_value = ansparams
    obj.getConfigValue = lambda _host, _key: ""
    return obj


def _prov():
    """ProvisioningService with mocked logger, switch and DB."""
    obj = ProvisioningService.__new__(ProvisioningService)
    obj.logger = mock.MagicMock()
    obj.switch = mock.MagicMock()
    obj.switch.plugin._applyNewConfig.return_value = (None, None)
    obj.switch.getAnsibleParams.return_value = {}
    obj.switch.getSystemValidPortName.side_effect = lambda port: port
    obj.dbI = mock.MagicMock()
    obj.yamlconfuuid = {}
    obj.activateretry = {}
    return obj


class RoutingDictCompareTest(unittest.TestCase):
    """RoutingService.dictCompare marks running entries absent and reports a difference."""

    def test_missing_present_marked_absent(self):
        """A running 'present' key missing from the new config becomes 'absent' and returns True (#136, #340, 0d62dab)."""
        new = {}
        self.assertTrue(rsmod.dictCompare(new, {"a": "present"}))
        self.assertEqual(new, {"a": "absent"})

    def test_equal_dicts(self):
        """Equal dicts report no difference and are left unchanged (#562, 0f187f4)."""
        new = {"a": "present", "b": {"c": "present"}}
        self.assertFalse(rsmod.dictCompare(new, {"a": "present", "b": {"c": "present"}}))
        self.assertEqual(new, {"a": "present", "b": {"c": "present"}})

    def test_other_values_copied(self):
        """Non present/absent values (asn, remote_asn) are copied into the new config (#828, dd9c29e)."""
        new = {}
        rsmod.dictCompare(new, {"remote_asn": 65000, "x": {"remote_asn": 65001, "state": "present"}})
        self.assertEqual(new["remote_asn"], 65000)
        self.assertEqual(new["x"]["remote_asn"], 65001)

    def test_nested_missing_marked_absent(self):
        """Nested 'present' entries missing from the new config become 'absent' (#136, #340)."""
        new = {"ipv6": {"2001:db8::/64": {"sense-a-mapin": "present"}}}
        self.assertTrue(rsmod.dictCompare(new, {"ipv6": {"2001:db8::/64": {"sense-a-mapin": "present", "sense-b-mapin": "present"}}}))
        self.assertEqual(new["ipv6"]["2001:db8::/64"]["sense-b-mapin"], "absent")

    # Known bug at HEAD: dictCompare({}, {"2001:db8::/64": "present", "zz": {"x": "absent"}}) returns False though the prefix was set absent. Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_difference_independent_of_key_order(self):
        """A difference found before a later nested key is still reported (#136, #340)."""
        for running in (
            {"2001:db8::/64": "present", "zz": {"x": "absent"}},
            {"zz": {"x": "absent"}, "2001:db8::/64": "present"},
        ):
            with self.subTest(order=list(running)):
                new = {}
                self.assertTrue(rsmod.dictCompare(new, running))

    # Known bug at HEAD: dictCompare({}, {"x": {"state": "absent"}}) raises KeyError('x') (key deleted twice). Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_absent_subtree_no_keyerror(self):
        """An already absent running subtree is dropped without raising (#136, #340)."""
        new = {}
        rsmod.dictCompare(new, {"x": {"state": "absent"}})
        self.assertNotIn("x", new)


class GenerateGroupNameTest(unittest.TestCase):
    """RoutingService.generateGroupName derives the Juniper BGP group from the rst URN."""

    def test_default_when_empty(self):
        """No networks, neighbors, prefix lists or route maps -> DEFAULT (#823, 46ad336)."""
        for active in ({}, {"state": "present", "asn": 65000}, {"neighbor": {}, "prefix_list": {}}):
            with self.subTest(active=active):
                self.assertEqual(rsmod.RoutingService.generateGroupName(active, RSTURN), "DEFAULT")

    def test_table_uuid(self):
        """The table+ segment of the URN is the group name (#823, 46ad336)."""
        active = {"neighbor": {"ipv6": {"2001:db8:0:0:0:0:0:1": {"state": "present"}}}}
        for line, expected in (
            (RSTURN, "287df8cb-0c4b-4a8d-9a35-36a9d5a6c0bb"),
            ("urn:ogf:network:sense-site:2024:service+rst:table+GRP1:route+r1", "GRP1"),
            ("urn:ogf:network:sense-site:2024:service+rst:table+GRP1", "GRP1"),
        ):
            with self.subTest(line=line):
                self.assertEqual(rsmod.RoutingService.generateGroupName(active, line), expected)

    def test_no_table_raises(self):
        """A non-empty config with no table+ segment raises, so applyIndvConfig skips the apply (#823, 46ad336)."""
        with mock.patch("builtins.print"), self.assertRaisesRegex(Exception, "Error while generating group name"):
            rsmod.RoutingService.generateGroupName({"neighbor": {"ipv6": {"x": {}}}}, "GRP1")


class RstBuildTest(unittest.TestCase):
    """RoutingService builders turn hasRoute entries into sense_bgp yaml."""

    def test_shared_prefix_and_normalized_neighbor(self):
        """Two routes to one prefix keep both mapin entries; the neighbor IP key is normalized (#174, #178, 672c718, #340)."""
        prefix = "2001:db8:100::/64"
        routes = {
            "urn:route+r1": {
                "routeTo": {"ipv6-prefix-list": {"value": prefix}, "bgp-private-asn": {"value": 65001}},
                "nextHop": {"ipv6-address": {"value": "2001:0db8::0001"}},
                "routeFrom": {"ipv6-prefix-list": {"value": "2001:db8:200::/64"}},
            },
            "urn:route+r2": {
                "routeTo": {"ipv6-prefix-list": {"value": [prefix]}, "bgp-private-asn": {"value": 65002}},
                "nextHop": {"ipv6-address": {"value": "2001:db8::2"}},
            },
        }
        obj = _routing()
        obj._addparamsrst({"sw1": {"rst": {"hasRoute": routes}}, "notaswitch": {}}, ["sw1"])
        bgp = obj.yamlconfuuid["rst"]["c"]["sw1"]["sense_bgp"]
        ruid1, ruid2 = generateMD5("urn:route+r1"), generateMD5("urn:route+r2")
        self.assertEqual(bgp["prefix_list"]["ipv6"][prefix], {f"sense-{ruid1}-mapin": "present", f"sense-{ruid2}-mapin": "present"})
        self.assertIn("2001:db8:0:0:0:0:0:1", bgp["neighbor"]["ipv6"])
        self.assertNotIn("2001:0db8::0001", bgp["neighbor"]["ipv6"])
        self.assertEqual(bgp["neighbor"]["ipv6"]["2001:db8:0:0:0:0:0:1"]["remote_asn"], 65001)
        self.assertEqual(bgp["state"], "present")
        self.assertEqual(bgp["belongsTo"], "c")
        self.assertNotIn("notaswitch", obj.yamlconfuuid["rst"]["c"])


class VswDictCompareTest(unittest.TestCase):
    """VirtualSwitchingService.dictCompare compares IP addresses in normalized form."""

    def test_ipv6_spelling_not_absent(self):
        """The same IPv6 written differently on the device does not produce an absent entry (#158, 5bdd6dd, #154, #219, 7602c48)."""
        obj = _vsw()
        obj._addIPv6Address("sw1", "Eth1", {"hasLabel": {"value": 3610}, "hasNetworkAddress": {"ipv6-address": {"value": "2001:0db8::1/64"}}}, {})
        new = obj.yamlconfuuid["vsw"]["u1"]["sw1"]["interface"]["Vlan3610"]["ipv6_address"]
        for running in ("2001:db8:0:0:0:0:0:1/64", "2001:0db8::1/64", "2001:db8::1/64"):
            with self.subTest(running=running):
                vswmod.dictCompare(new, {running: "present"}, "ipv6_address")
                self.assertNotIn("absent", new.values())

    def test_other_ip_marked_absent(self):
        """A device IP that is not in the new config is marked absent (#219, 7602c48)."""
        new = {"10.0.0.1/24": "present"}
        vswmod.dictCompare(new, {"10.0.0.2/24": "present"}, "ipv4_address")
        self.assertEqual(new, {"10.0.0.1/24": "present", "10.0.0.2/24": "absent"})


class CompareVswTest(unittest.TestCase):
    """VirtualSwitchingService.compareVsw marks removed VLANs and members absent."""

    @staticmethod
    def _new(obj, interfaces):
        """Set the new vsw config for u1 on sw1 and return its interface section."""
        obj.yamlconfuuid = {"vsw": {"u1": {"sw1": {"interface": interfaces}}}}
        return obj.yamlconfuuid["vsw"]["u1"]["sw1"]["interface"]

    def test_removed_member_and_absent_vlan(self):
        """Removed member goes absent; an already absent VLAN is not re-added (#219, 7602c48, #565, #579, a89580a)."""
        obj = _vsw()
        new = self._new(obj, {"Vlan3610": {"state": "present", "vlanid": 3610, "name": "Vlan3610", "tagged_members": {"Eth1": "present"}}})
        running = {
            "Vlan3610": {"state": "present", "vlanid": 3610, "name": "Vlan3610", "tagged_members": {"Eth1": "present", "Eth2": "present"}},
            "Vlan3611": {"state": "absent", "vlanid": 3611, "name": "Vlan3611", "tagged_members": {"Eth1": "present"}},
        }
        self.assertTrue(obj.compareVsw("sw1", running, "u1"))
        self.assertEqual(new["Vlan3610"]["tagged_members"], {"Eth1": "present", "Eth2": "absent"})
        self.assertNotIn("Vlan3611", new)

    def test_removed_vlan_set_absent(self):
        """A running VLAN missing from the new config is set absent and keeps its vlanid (#565, #579, a89580a)."""
        obj = _vsw()
        new = self._new(obj, {})
        running = {"Vlan3612": {"state": "present", "vlanid": 3612, "name": "Vlan3612", "tagged_members": {"Eth1": "present"}}}
        self.assertTrue(obj.compareVsw("sw1", running, "u1"))
        self.assertEqual(new["Vlan3612"]["state"], "absent")
        self.assertEqual(new["Vlan3612"]["vlanid"], 3612)

    def test_empty_running(self):
        """Empty running config with a new VLAN is a difference; both empty is not (#219, 7602c48)."""
        obj = _vsw()
        self._new(obj, {"Vlan3610": {"state": "present", "vlanid": 3610}})
        self.assertTrue(obj.compareVsw("sw1", {}, "u1"))
        self._new(obj, {})
        self.assertFalse(obj.compareVsw("sw1", {}, "u1"))


class DefaultVlanNameTest(unittest.TestCase):
    """VirtualSwitchingService._getdefaultVlan names VLANs per vendor mode."""

    def test_vlan_name(self):
        """Vlan<id> by default, VLAN-<id> for Junos mx/ptx vlanmode (#363, ad789d4)."""
        for ansparams, expected in ((None, "Vlan3615"), ({}, "Vlan3615"), ({"vlanmode": "standard"}, "Vlan3615"), ({"vlanmode": "mx"}, "VLAN-3615"), ({"vlanmode": "ptx"}, "VLAN-3615")):
            with self.subTest(ansparams=ansparams):
                obj = _vsw(ansparams)
                vlan = obj._getdefaultVlan("sw1", "Eth1", {"hasLabel": {"value": 3615}})
                self.assertEqual(vlan["name"], expected)
                self.assertEqual(vlan["vlanid"], 3615)
                self.assertIn(expected, obj.yamlconfuuid["vsw"]["u1"]["sw1"]["interface"])


class FinalStateTest(unittest.TestCase):
    """ProvisioningService._identifyFinalState derives the sense_bgp state from nested entries."""

    def test_final_state(self):
        """All nested absent or nothing nested -> absent; any nested present -> present (#856, ccbd654, c9df3ef)."""
        for conf, expected in (
            ({"state": "present", "neighbor": {"a": {"state": "absent"}}}, "absent"),
            ({"state": "present", "asn": 65000, "vrf": "v", "neighbor": {"a": {"state": "absent"}}}, "absent"),
            ({"state": "absent", "neighbor": {"a": {"state": "present"}}}, "present"),
            ({"state": "present", "neighbor": {"a": {"state": "absent"}}, "ipv6_network": {"2001:db8::/64": "present"}}, "present"),
            ({"state": "present"}, "absent"),
            ({}, "absent"),
        ):
            with self.subTest(conf=conf):
                self.assertEqual(ProvisioningService._identifyFinalState(conf), expected)


class ReportStateTest(unittest.TestCase):
    """ProvisioningService.__identifyReportState maps apply results to delta states."""

    def test_report_state(self):
        """present/absent x ok/error map to (de)activated / (de)activate-error; empty -> None; unknown -> unknown (c9df3ef)."""
        obj = _prov()
        for items, uuidstate, expected in (
            ({"state": "present"}, "ok", "activated"),
            ({"state": "present"}, "error", "activate-error"),
            ({"state": "absent"}, "ok", "deactivated"),
            ({"state": "absent"}, "error", "deactivate-error"),
            ({}, "ok", None),
            ({"state": "weird"}, "ok", "unknown"),
            ({"state": "present"}, "weird", "unknown"),
        ):
            with self.subTest(items=items, uuidstate=uuidstate):
                self.assertEqual(obj._ProvisioningService__identifyReportState(items, acttype="vsw", uuidstate=uuidstate), expected)


class CheckIfEmptyTest(unittest.TestCase):
    """ProvisioningService._checkifEmpty skips applying empty configs."""

    def test_check_if_empty(self):
        """sense_bgp without networks/neighbors/prefixes/route maps is empty; anything else needs content (#855, da8343f)."""
        for key, conf, expected in (
            ("sense_bgp", {"neighbor": {}}, True),
            ("sense_bgp", {"state": "present", "asn": 65000, "belongsTo": "c", "neighbor": {}}, True),
            ("sense_bgp", {"neighbor": {"ipv6": {}}}, False),
            ("sense_bgp", {"ipv6_network": {"2001:db8::/64": "present"}}, False),
            ("interface", {}, True),
            ("interface", {"Vlan3610": {"state": "present"}}, False),
        ):
            with self.subTest(key=key, conf=conf):
                self.assertEqual(ProvisioningService._checkifEmpty(key, conf), expected)


class ApplyIndvConfigTest(unittest.TestCase):
    """ProvisioningService.applyIndvConfig works when the device host config is empty."""

    def test_empty_host_config_vsw(self):
        """getHostConfig returning {} does not raise and the vsw delta is written and reported (#373, 8f5bf53, #377, 584082b, #141)."""
        obj = _prov()
        obj.switch.plugin.getHostConfig.return_value = {}
        vlan = {"state": "present", "vlanid": 3610, "name": "Vlan3610", "tagged_members": {"Eth1": "present"}}
        obj.yamlconfuuid = {"vsw": {"u1": {"sw1": {"interface": {"Vlan3610": vlan}}}}}
        obj.applyIndvConfig("sw1", "u1", "interface", "vsw")
        written = obj.switch.plugin._writeHostConfig.call_args[0][1]
        self.assertEqual(written["interface"], {"Vlan3610": vlan})
        self.assertIn("ansparams", written)
        row = obj.dbI.insert.call_args[0][1][0]
        self.assertEqual((row["uuid"], row["hostport"], row["uuidstate"]), ("u1", "Eth1", "activated"))

    def test_empty_host_config_rst(self):
        """getHostConfig returning {} does not raise for sense_bgp and the group name comes from the URN (#373, 8f5bf53, #823, 46ad336)."""
        obj = _prov()
        obj.switch.plugin.getHostConfig.return_value = {}
        bgp = {"state": "present", "neighbor": {"ipv6": {"2001:db8:0:0:0:0:0:1": {"state": "present", "remote_asn": 65001}}}}
        obj.yamlconfuuid = {"rst": {RSTURN: {"sw1": {"sense_bgp": bgp}}}}
        obj.applyIndvConfig("sw1", RSTURN, "sense_bgp", "rst")
        written = obj.switch.plugin._writeHostConfig.call_args[0][1]
        self.assertEqual(written["sense_bgp"]["groupName"], "287df8cb-0c4b-4a8d-9a35-36a9d5a6c0bb")
        self.assertEqual(written["sense_bgp"]["state"], "present")


if __name__ == "__main__":
    unittest.main()
