"""Unit tests for GitConfig accessors and vlan/IP list generation, LookUpService vlan/IP bookkeeping and RDF IP helpers.

No SiteFE instance, config, or database required.
"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

# LookUpService pulls in Backends.parsers and PolicyService, which load the startup config, Git config and DB at import; stub them.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    ):
        from SiteFE.LookUpService.lookup import LookUpService
        from SiteFE.LookUpService.modules.rdfhelper import RDFHelper, _genIPv4, _genIPv6
        from SiteRMLibs.CustomExceptions import (
            VLAN_MANUAL_CONFIG_MISMATCH,
            NoOptionError,
            NoSectionError,
        )
        from SiteRMLibs.GitConfig import GitConfig
        from SiteRMLibs.MainUtilities import getUTCnow

# pylint: disable=protected-access

SW = "sw1"


def _config(main):
    """GitConfig holding only the MAIN section."""
    conf = GitConfig.__new__(GitConfig)
    conf.config = {"MAIN": main}
    return conf


def _lookup(main=None):
    """LookUpService with only the vlan/IP bookkeeping state."""
    lus = LookUpService.__new__(LookUpService)
    lus.logger = mock.MagicMock()
    lus.config = _config(main or {})
    lus.URIs = {"vlans": {}, "ips": {}}
    lus.usedVlans = {"deltas": {}, "system": {}}
    lus.usedIPs = {"deltas": {}, "system": {}}
    lus.warnings = []
    lus.warningcodes = []
    return lus


class GitConfigAccessTest(unittest.TestCase):
    """configparser-like accessors on the MAIN dict (5ffbdbe, #360, af9fc19, #745, 493e4ea)."""

    def setUp(self):
        """Config with one switch section."""
        self.conf = _config({SW: {"a": 1, "allvlans": False}})

    def test_get_default(self):
        """A given default is returned for a missing section or option, including falsy defaults (5ffbdbe)."""
        self.assertEqual(self.conf.get("x", "y", default=[]), [])
        self.assertEqual(self.conf.get(SW, "z", default=0), 0)
        self.assertEqual(self.conf.get(SW, "a", default=5), 1)

    def test_get_missing_raises(self):
        """Without a default, a missing section raises NoSectionError and a missing option NoOptionError (#360, af9fc19)."""
        with self.assertRaises(NoSectionError):
            self.conf.get("x", "y")
        with self.assertRaises(NoOptionError):
            self.conf.get(SW, "z")

    def test_falsy_option(self):
        """A present option with a falsy value still counts as present and reads as False (#745, 493e4ea)."""
        self.assertTrue(self.conf.has_option(SW, "allvlans"))
        self.assertFalse(self.conf.get(SW, "allvlans"))
        self.assertFalse(self.conf.getboolean(SW, "allvlans"))
        self.assertFalse(self.conf.has_option(SW, "z"))
        self.assertFalse(self.conf.has_option("nope", "a"))

    def test_has_section(self):
        """has_section is True only for configured sections."""
        self.assertTrue(self.conf.has_section(SW))
        self.assertFalse(self.conf.has_section("nope"))

    def test_getboolean_strings(self):
        """String and int booleans from yaml are parsed."""
        conf = _config({SW: {"t1": "true", "t2": "Yes", "t3": 1, "f1": "false", "f2": "0", "f3": True}})
        for key, expected in {"t1": True, "t2": True, "t3": True, "f1": False, "f2": False, "f3": True}.items():
            with self.subTest(key=key):
                self.assertEqual(conf.getboolean(SW, key), expected)


class GitConfigVlanRangeTest(unittest.TestCase):
    """vlan_range strings become int lists for devices and ports (#223, #238, b064ef7, #762, 8c0e57b, #763, 96cd733)."""

    def _generate(self, swconf):
        """Run VLAN list generation for one switch and return its section."""
        conf = _config({SW: swconf})
        conf._GitConfig__generatevlaniplists()
        return conf.config["MAIN"][SW]

    def test_range_parsing(self):
        """Ranges, single values and spaces combine into one deduplicated list (#223, #238, b064ef7)."""
        conf = _config({})
        cases = [
            ("3600-3602, 3601,3610", [3600, 3601, 3602, 3610]),
            ("3600", [3600]),
            (3600, [3600]),
            ([3600, "3601-3602"], [3600, 3601, 3602]),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(sorted(conf._GitConfig__genVlansRange(value)), expected)

    def test_reversed_range_raises(self):
        """A reversed or zero-width range is a configuration error (b064ef7)."""
        conf = _config({})
        for value in ["3610-3600", "3600-3600"]:
            with self.subTest(value=value), self.assertRaisesRegex(Exception, "Vlan Range equal or lower"):
                conf._GitConfig__genVlansRange(value)

    def test_port_lists_and_union(self):
        """Ports with their own range get it, ports without inherit the device list, all_vlan_range_list is the union (#762, 8c0e57b, #763, 96cd733)."""
        out = self._generate({"vlan_range": "3600-3602", "ports": {"p1": {"vlan_range": "3700, 3601"}, "p2": {}}})
        self.assertEqual(sorted(out["vlan_range_list"]), [3600, 3601, 3602])
        self.assertEqual(sorted(out["ports"]["p1"]["vlan_range_list"]), [3601, 3700])
        self.assertEqual(sorted(out["ports"]["p2"]["vlan_range_list"]), [3600, 3601, 3602])
        self.assertEqual(out["ports"]["p2"]["vlan_range"], "3600-3602")
        self.assertEqual(sorted(out["all_vlan_range_list"]), [3600, 3601, 3602, 3700])

    def test_no_device_range(self):
        """A device without vlan_range gets no generated lists."""
        out = self._generate({"ports": {"p1": {"vlan_range": "10"}}})
        self.assertNotIn("vlan_range_list", out)
        self.assertNotIn("all_vlan_range_list", out)


class GitConfigIPListTest(unittest.TestCase):
    """IP pools are accepted as a comma string or a yaml list (#461, 9c10223, #223)."""

    KEY = "ipv4-address-pool"

    def _generate(self, value):
        """Run IP list generation for one switch and return its section."""
        conf = _config({SW: {self.KEY: value}})
        conf.generateIPList(SW, self.KEY, value)
        return conf.config["MAIN"][SW]

    def test_list_input(self):
        """A yaml list sets the -list key and the joined string (#461, 9c10223)."""
        out = self._generate(["10.0.0.0/24", "10.0.1.0/24"])
        self.assertEqual(out[f"{self.KEY}-list"], ["10.0.0.0/24", "10.0.1.0/24"])
        self.assertEqual(out[self.KEY], "10.0.0.0/24,10.0.1.0/24")

    def test_string_input_dedup(self):
        """A comma string drops empty items and duplicates (#223)."""
        out = self._generate("a,b,,a")
        self.assertEqual(sorted(out[f"{self.KEY}-list"]), ["a", "b"])

    def test_other_keys_untouched(self):
        """Keys that are not IP pools are left alone."""
        conf = _config({SW: {"vlan_range": "1,2"}})
        conf.generateIPList(SW, "vlan_range", "1,2")
        self.assertEqual(conf.config["MAIN"][SW], {"vlan_range": "1,2"})

    # Known bug at HEAD: "10.0.0.0/24, 10.0.1.0/24" -> -list keeps " 10.0.1.0/24", which ip_network rejects. Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_string_input_strips_spaces(self):
        """Spaces after commas are not kept in the pool entries (#223)."""
        out = self._generate("10.0.0.0/24, 10.0.1.0/24")
        self.assertEqual(sorted(out[f"{self.KEY}-list"]), ["10.0.0.0/24", "10.0.1.0/24"])

    # Known bug at HEAD: [] -> AttributeError ('list' object has no attribute 'split'). Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_empty_list_input(self):
        """An empty yaml list gives an empty pool instead of raising (#461)."""
        out = self._generate([])
        self.assertEqual(out.get(f"{self.KEY}-list", []), [])


class LookUpVlansTest(unittest.TestCase):
    """Vlan bookkeeping between deltas, the device and the model."""

    def test_filter_out_used_vlans(self):
        """Vlans used by deltas or the system are removed from a copy; the config list is not mutated (#766, dd21986, 96cd733)."""
        lus = _lookup()
        lus.usedVlans = {"deltas": {SW: [101]}, "system": {SW: [102]}}
        vlanrange = [100, 101, 102]
        self.assertEqual(lus.filterOutAvailbVlans(SW, vlanrange), [100])
        self.assertEqual(vlanrange, [100, 101, 102])
        self.assertEqual(lus.filterOutAvailbVlans("other", vlanrange), [100, 101, 102])

    def test_manual_vlan_warning(self):
        """Only a SENSE-range vlan on the device that no delta owns is reported, and switch warnings are carried over (#745, 493e4ea, #747, 2c07c5b)."""
        lus = _lookup({SW: {"all_vlan_range_list": [3611, 3612]}})
        lus.usedVlans = {"deltas": {SW: [3611]}, "system": {SW: [3611, 3612, 3700], "host1": [3612]}}
        lus.switch = SimpleNamespace(getWarnings=lambda: [("sw warn", 7)])
        lus.addWarning = mock.MagicMock()
        lus.checkVlansWarnings()
        self.assertEqual(lus.addWarning.call_count, 1)
        args, kwargs = lus.addWarning.call_args
        self.assertIn("3612", args[0])
        self.assertIn(SW, args[0])
        self.assertEqual(kwargs.get("code"), VLAN_MANUAL_CONFIG_MISMATCH)
        self.assertEqual((lus.warnings, lus.warningcodes), (["sw warn"], [7]))

    def test_unique_vlan_uris(self):
        """String labels become int keys, repeated vlans are recorded once, and not-yet-started deltas are skipped (#452, 4638e06, #547, 3faef0b, #688, 49c196b)."""
        future = {"existsDuring": {"start": getUTCnow() + 3600, "end": getUTCnow() + 7200}}
        lus = _lookup()
        lus.activeDeltas = {
            "output": {
                "vsw": {
                    "net1": {SW: {"Port1": {"uri": "urn:a:vlanport+3611", "hasLabel": {"value": "3611"}}}},
                    "net2": {SW: {"Port1": {"uri": "urn:a:vlanport+3611", "hasLabel": {"value": 3611}}}},
                    "net3": {"_params": future, SW: {"Port2": {"uri": "urn:a:vlanport+3700", "hasLabel": {"value": 3700}}}},
                    "net4": {SW: {"_params": future, "Port3": {"uri": "urn:a:vlanport+3701", "hasLabel": {"value": 3701}}}},
                }
            }
        }
        lus._getUniqueVlanURIs("vsw")
        self.assertEqual(lus.URIs["vlans"], {SW: {"Port1": {3611: "urn:a:vlanport+3611"}}})
        self.assertEqual(lus.usedVlans["deltas"], {SW: [3611]})


class LookUpSystemIPsTest(unittest.TestCase):
    """recordSystemIPs collects device IPs not owned by deltas (#750, 191a344)."""

    def test_record_system_ips(self):
        """Only ipv4/ipv6 keys are used, entries without masklen are skipped, and delta-owned or repeated IPs are not recorded (#750, 191a344)."""
        lus = _lookup()
        lus.usedIPs["deltas"] = {SW: {"ipv4": ["10.0.0.2/24"], "ipv6": []}}
        lus.recordSystemIPs(SW, "lldp", [{"address": "10.9.9.9", "masklen": 24}])
        self.assertNotIn(SW, lus.usedIPs["system"])
        entries = [
            {"address": "10.0.0.1", "masklen": 24},
            {"address": "10.0.0.3"},
            {"address": "10.0.0.2", "masklen": 24},
            {"address": "10.0.0.1", "masklen": 24},
        ]
        lus.recordSystemIPs(SW, "ipv4", entries)
        self.assertEqual(lus.usedIPs["system"][SW], {"ipv4": ["10.0.0.1/24"], "ipv6": []})


class RDFIPHelpersTest(unittest.TestCase):
    """IP address keys and values written into the model (#318, #362, #327, #325, #481, d697445, #748, dca984f)."""

    def setUp(self):
        """RDFHelper that records graph writes instead of building a model."""
        self.helper = RDFHelper.__new__(RDFHelper)
        self.helper.logger = mock.MagicMock()
        self.helper.URIs = {"vlans": {}, "ips": {}}
        self.added = []
        self.set = []
        self.helper.addToGraph = lambda sub, pred, obj: self.added.append((sub, pred, obj))
        self.helper.setToGraph = lambda sub, pred, obj: self.set.append((sub, pred, obj))

    def test_masklen_fallback(self):
        """Missing masklen falls back to /32 for IPv4 and /64 (or the subnet length) for IPv6 (#318, #362)."""
        cases = [
            (_genIPv4, {"address": "10.0.0.1"}, "10.0.0.1/32"),
            (_genIPv4, {"address": "10.0.0.1", "masklen": 24}, "10.0.0.1/24"),
            (_genIPv6, {"address": "2001:db8::1"}, "2001:db8::1/64"),
            (_genIPv6, {"address": "2001:db8::1", "subnet": "2001:db8::/48"}, "2001:db8::1/48"),
            (_genIPv6, {"address": "2001:db8::1", "masklen": 127}, "2001:db8::1/127"),
            (_genIPv4, {"masklen": 24}, ""),
            (_genIPv6, None, ""),
        ]
        for func, value, expected in cases:
            with self.subTest(func=func.__name__, value=value):
                self.assertEqual(func(self.helper, value, "ipv", esc=False), expected)

    def test_ipv6_key_java_format(self):
        """Escaped IPv6 keys use the long Java form so short and long spellings give one key (#327, #325)."""
        self.assertEqual(_genIPv6(self.helper, {"address": "2001:db8::1", "masklen": 64}, "ipv6"), "2001_db8_0_0_0_0_0_1_64")
        self.assertEqual(_genIPv6(self.helper, {"address": "2001:0db8:0:0:0:0:0:0001", "masklen": 64}, "ipv6"), "2001_db8_0_0_0_0_0_1_64")

    def test_generate_key_wraps_dict(self):
        """A single IP dict (Dell OS9) is handled like a one-item list (#481, d697445)."""
        out = self.helper.generateKey({"address": "10.0.0.1", "masklen": 24}, "ipv4")
        self.assertEqual(out, [{"key": "ipv4", "subkey": "10.0.0.1-24", "val": {"address": "10.0.0.1", "masklen": 24}}])
        out = self.helper.generateKey([{"address": "2001:db8::1", "masklen": 64}], "ipv6")
        self.assertEqual([item["subkey"] for item in out], ["2001_db8_0_0_0_0_0_1_64"])
        self.assertEqual(self.helper.generateKey("Ethernet1/1", "x"), "Ethernet1-1")
        self.assertEqual(self.helper.generateKey(5, "x"), "5")

    def _types(self):
        """mrs:type values written to the graph."""
        return [obj[0] for _sub, pred, obj in self.added if pred == ["mrs", "type"]]

    def test_delta_ip_unknown_uri(self):
        """A delta IP without a known URI gets the generated label and types ipv6-address and unverifiable (#748, dca984f)."""
        self.helper._addVals("ipv6", "ipv6", "2001:db8::1/64", "sw1:port1", delta=True)
        label = "sw1:port1:ipv6-address+2001_db8_0_0_0_0_0_1_64"
        self.assertEqual(sorted(self._types()), ["ipv6-address", "unverifiable"])
        self.assertIn((["site", "sw1:port1"], ["mrs", "hasNetworkAddress"], ["site", label]), self.added)
        self.assertEqual([item[0] for item in self.set], [["site", label]])

    def test_delta_ip_known_uri(self):
        """A delta IP with a known URI reuses that URI and its type (#748, dca984f)."""
        self.helper.URIs["ips"]["2001:db8:0:0:0:0:0:1/64"] = {"uri": "urn:known:ip", "type": "ipv6-address"}
        self.helper._addVals("ipv6", "ipv6", "2001:db8::1/64", "sw1:port1", delta=True)
        self.assertEqual(self._types(), ["ipv6-address"])
        self.assertIn((["site", "sw1:port1"], ["mrs", "hasNetworkAddress"], ["site", "urn:known:ip"]), self.added)

    def test_system_ip_single_type(self):
        """A device IP (delta false) gets only the address type (#748, dca984f)."""
        self.helper._addVals("ipv4", "10.0.0.1-24", {"address": "10.0.0.1", "masklen": 24}, "sw1:port1")
        self.assertEqual(self._types(), ["ipv4-address"])
        self.assertIn((["site", "sw1:port1"], ["mrs", "hasNetworkAddress"], ["site", "sw1:port1:ipv4-address+10.0.0.1-24"]), self.added)

    def test_empty_ip_skipped(self):
        """An empty address/masklen pair or empty subkey adds nothing to the graph (#748)."""
        self.helper._addVals("ipv4", "x", {"address": "", "masklen": ""}, "sw1:port1")
        self.helper._addVals("ipv4", "", {"address": "10.0.0.1", "masklen": 24}, "sw1:port1")
        self.assertEqual((self.added, self.set), ([], []))


if __name__ == "__main__":
    unittest.main()
