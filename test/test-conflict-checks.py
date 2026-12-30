"""Unit tests for PolicyService ConflictChecker delta checks (timing, VLAN, IP, RST, bandwidth, label swapping).

No SiteFE instance, config, or database required.
"""

import unittest
from types import SimpleNamespace
from unittest import mock

from SiteFE.PolicyService.deltachecks import ConflictChecker, _normalize_ip
from SiteRMLibs.CustomExceptions import NoOptionError, NoSectionError, OverlapException
from SiteRMLibs.MainUtilities import getUTCnow

# pylint: disable=protected-access

DAY = 86400
T0 = 1900000000
SW = "sw0"
DTN = "dtn1"


def _checker(newid="new"):
    """ConflictChecker with only the attributes the checks use."""
    cc = ConflictChecker.__new__(ConflictChecker)
    cc.logger = mock.MagicMock()
    cc.config = mock.MagicMock()
    cc.newid = newid
    cc.oldid = ""
    cc.checkmethod = "vsw"
    return cc


def _port(vlan=None, ipv4=None, ipv6=None, bw=None, bwtype="guaranteedCapped"):
    """Model port entry as produced by parseModel."""
    out = {}
    if vlan is not None:
        out["hasLabel"] = {"value": vlan}
    addrs = {}
    if ipv4:
        addrs["ipv4-address"] = {"value": ipv4}
    if ipv6:
        addrs["ipv6-address"] = {"value": ipv6}
    if addrs:
        out["hasNetworkAddress"] = addrs
    if bw is not None:
        out["hasService"] = {"type": bwtype, "reservableCapacity": bw, "unit": "mbps"}
    return out


def _conn(start, end, hosts):
    """vsw connection entry with an existsDuring window."""
    out = {"_params": {"existsDuring": {"start": start, "end": end}}}
    out.update(hosts)
    return out


def _rst(nextHop=None, routeFrom=None, routeTo=None, iptype="ipv6"):
    """rst host entry with a single route."""
    route = {}
    if nextHop:
        route["nextHop"] = {f"{iptype}-address": {"value": nextHop}}
    if routeFrom:
        route["routeFrom"] = {f"{iptype}-prefix-list": {"value": routeFrom}}
    if routeTo:
        route["routeTo"] = {f"{iptype}-prefix-list": {"value": routeTo}}
    return {iptype: {"hasRoute": {"r1": route}}}


class TimeOverlapTest(unittest.TestCase):
    """Time window overlap is never negative and only counts real overlap."""

    def test_overlap_count(self):
        """Disjoint and touching windows give 0, partial overlap gives its length (#958, 4cb97d9)."""
        cc = _checker()
        cases = [
            ("disjoint", (T0, T0 + DAY), (T0 + 2 * DAY, T0 + 3 * DAY), 0),
            ("disjoint reversed", (T0 + 2 * DAY, T0 + 3 * DAY), (T0, T0 + DAY), 0),
            ("partial", (T0, T0 + 2 * DAY), (T0 + DAY, T0 + 3 * DAY), DAY),
            ("touching", (T0, T0 + DAY), (T0 + DAY, T0 + 2 * DAY), 0),
            ("contained", (T0, T0 + 3 * DAY), (T0 + DAY, T0 + 2 * DAY), DAY),
        ]
        for name, win1, win2, expected in cases:
            with self.subTest(name):
                r1 = cc.getTimeRanges(_conn(*win1, {}))
                r2 = cc.getTimeRanges(_conn(*win2, {}))
                self.assertEqual(cc._overlap_count(r1, r2), expected)

    def test_check_if_overlap(self):
        """_checkIfOverlap is False for disjoint/touching windows and True for overlapping ones (#546, #559, a6c5632)."""
        cc = _checker()
        self.assertFalse(cc._checkIfOverlap(_conn(T0, T0 + DAY, {}), _conn(T0 + 2 * DAY, T0 + 3 * DAY, {})))
        self.assertFalse(cc._checkIfOverlap(_conn(T0, T0 + DAY, {}), _conn(T0 + DAY, T0 + 2 * DAY, {})))
        self.assertTrue(cc._checkIfOverlap(_conn(T0, T0 + 2 * DAY, {}), _conn(T0 + DAY, T0 + 3 * DAY, {})))

    def test_no_params_always_overlap(self):
        """Deltas without existsDuring use the default lifetime and overlap any window (#514)."""
        cc = _checker()
        self.assertTrue(cc._checkIfOverlap({SW: {}}, _conn(T0, T0 + DAY, {})))


class VlanReuseTest(unittest.TestCase):
    """Same VLAN on the same device is rejected only when windows overlap."""

    def _old(self, start, end, port="Ethernet1/1", ipv4=None):
        """Old config with one vsw delta on the given port and window."""
        return {"vsw": {"old": _conn(start, end, {SW: {port: _port(vlan=1500, ipv4=ipv4)}})}}

    def test_same_vlan_other_port_overlapping_time(self):
        """Same VLAN via a different port of the same switch in an overlapping window raises (#676, #686, 95e09cc)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {SW: {"Ethernet2/1": _port(vlan=1500)}})
        nStats = cc._getVlanIPs(new[SW])[0]
        with self.assertRaises(OverlapException):
            cc._checkIPOverlaps(nStats, new, SW, self._old(T0 + DAY, T0 + 3 * DAY))

    def test_same_vlan_disjoint_time(self):
        """Scheduled deltas reusing a VLAN in different windows do not conflict (#958, #546, #559, a6c5632)."""
        cc = _checker()
        for name, old in [("disjoint", self._old(T0 + 2 * DAY, T0 + 3 * DAY)), ("touching", self._old(T0 + DAY, T0 + 2 * DAY))]:
            with self.subTest(name):
                new = _conn(T0, T0 + DAY, {SW: {"Ethernet2/1": _port(vlan=1500)}})
                cc._checkIPOverlaps(cc._getVlanIPs(new[SW])[0], new, SW, old)

    def test_other_vlan_or_host_passes(self):
        """Different VLAN, different device, or same delta id do not conflict (#421)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {SW: {"Ethernet2/1": _port(vlan=1501)}})
        cc._checkIPOverlaps(cc._getVlanIPs(new[SW])[0], new, SW, self._old(T0, T0 + 2 * DAY))
        other = {"vsw": {"old": _conn(T0, T0 + 2 * DAY, {"sw1": {"Ethernet1/1": _port(vlan=1500)}})}}
        cc._checkIPOverlaps({"interface": "Ethernet2/1", "vlan": 1500}, new, SW, other)
        self_cc = _checker(newid="old")
        self_cc._checkIPOverlaps({"interface": "Ethernet2/1", "vlan": 1500}, new, SW, self._old(T0, T0 + 2 * DAY))

    def test_ip_overlap_other_vlan(self):
        """An overlapping IP in a time-overlapping delta raises even when VLANs differ (#421)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {SW: {"Ethernet2/1": _port(vlan=1501, ipv4="10.0.0.2/24")}})
        with self.assertRaises(OverlapException):
            cc._checkIPOverlaps(cc._getVlanIPs(new[SW])[0], new, SW, self._old(T0, T0 + 2 * DAY, ipv4="10.0.0.1/24"))


class ModifyAndEndTest(unittest.TestCase):
    """_isModify classifies deltas and checkEnd rejects new/changed deltas already ended."""

    def setUp(self):
        """Fix the reference time for the test."""
        self.now = getUTCnow()
        self.past = (self.now - 2 * DAY, self.now - DAY)
        self.future = (self.now - DAY, self.now + DAY)
        # _isModify pprints the diff to stdout on modify.
        patcher = mock.patch("SiteFE.PolicyService.deltachecks.pprint")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _hosts(self, vlan=1500):
        """Host items requesting the given VLAN on Ethernet1/1."""
        return {SW: {"Ethernet1/1": _port(vlan=vlan)}}

    def test_states(self):
        """Identical is unchanged, changed is modified, absent is new (#757, 406a22a)."""
        cc = _checker()
        old = {"vsw": {"new": _conn(*self.future, self._hosts())}}
        self.assertEqual(cc._isModify(old, _conn(*self.future, self._hosts()), True), "unchanged")
        self.assertEqual(cc._isModify(old, _conn(*self.future, self._hosts(1501)), True), "modified")
        self.assertEqual(cc._isModify({"vsw": {}}, _conn(*self.future, self._hosts()), True), "new")

    def test_new_delta_end_in_past(self):
        """A new delta whose end is already past raises (#514, #543, c125c70)."""
        cc = _checker()
        with self.assertRaises(OverlapException):
            cc._isModify({}, _conn(*self.past, self._hosts()), True)

    def test_resubmit_ended_delta(self):
        """Re-submitting an ended delta unchanged, or changed with the same timings, does not raise (#514, #543, c125c70)."""
        cc = _checker()
        old = {"vsw": {"new": _conn(*self.past, self._hosts())}}
        self.assertEqual(cc._isModify(old, _conn(*self.past, self._hosts()), True), "unchanged")
        self.assertEqual(cc._isModify(old, _conn(*self.past, self._hosts(1501)), True), "modified")

    def test_modify_end_into_past(self):
        """Changing an existing delta's lifetime to one already ended raises (#514, c125c70)."""
        cc = _checker()
        old = {"vsw": {"new": _conn(*self.future, self._hosts())}}
        with self.assertRaises(OverlapException):
            cc._isModify(old, _conn(*self.past, self._hosts()), True)

    def test_no_params_default_timings(self):
        """A delta without _params uses default timings and is accepted as new (#757, 406a22a)."""
        cc = _checker()
        self.assertEqual(cc._isModify({}, self._hosts(), True), "new")
        cc.checkEnd(self._hosts(), {})

    def test_not_new_delta_skips_end_check(self):
        """Re-checking active config (newDelta=False) never raises on ended entries (#543)."""
        cc = _checker()
        self.assertEqual(cc._isModify({}, _conn(*self.past, self._hosts()), False), "")


class VlanInRangeTest(unittest.TestCase):
    """_checkVlanInRange uses agent interface ranges for hosts and port-over-device ranges for switches."""

    def _polcls(self):
        """Policy class stub with switch VLAN ranges and one agent host."""
        raw = {SW: {"vlan_range_list": [1500, 1501], "ports": {"Ethernet1/1": {"vlan_range_list": [3000]}, "Ethernet2/1": {}}}}
        hosts = {DTN: {"hostinfo": {"NetInfo": {"interfaces": {"eth0": {"vlan_range_list": [100, 101]}, "eth1": {}}}}}}
        switch = SimpleNamespace(getSystemValidPortName=lambda name: name.replace("/", "-"))
        return SimpleNamespace(config=SimpleNamespace(getraw=lambda _key: raw), hosts=hosts, switch=switch)

    def test_host_interface_range(self):
        """Host VLAN must be in the agent-reported interface range; interfaces without a range accept any (#470, #614)."""
        polcls = self._polcls()
        ConflictChecker._checkVlanInRange(polcls, {"interface": "eth0", "vlan": 100}, DTN)
        ConflictChecker._checkVlanInRange(polcls, {"interface": "eth1", "vlan": 999}, DTN)
        with self.assertRaises(OverlapException):
            ConflictChecker._checkVlanInRange(polcls, {"interface": "eth0", "vlan": 102}, DTN)

    def test_host_unknown_interface(self):
        """Unknown host interface raises (#470)."""
        with self.assertRaises(OverlapException):
            ConflictChecker._checkVlanInRange(self._polcls(), {"interface": "eth9", "vlan": 100}, DTN)

    def test_switch_port_range_overrides_device(self):
        """Switch port vlan_range_list overrides the device range; ports without one use the device range (#543, #614)."""
        polcls = self._polcls()
        ConflictChecker._checkVlanInRange(polcls, {"interface": "Ethernet1-1", "vlan": 3000}, SW)
        ConflictChecker._checkVlanInRange(polcls, {"interface": "Ethernet2/1", "vlan": 1500}, SW)
        for intf, vlan in [("Ethernet1/1", 1500), ("Ethernet2/1", 3000), ("Ethernet9/1", 3000)]:
            with self.subTest(intf=intf, vlan=vlan), self.assertRaises(OverlapException):
                ConflictChecker._checkVlanInRange(polcls, {"interface": intf, "vlan": vlan}, SW)

    def test_unknown_host(self):
        """A device that is neither an agent host nor a configured switch raises (#470)."""
        with self.assertRaises(OverlapException):
            ConflictChecker._checkVlanInRange(self._polcls(), {"interface": "eth0", "vlan": 100}, "nohost")

    def test_missing_vlan_or_interface(self):
        """Entries without vlan or interface are skipped (#470)."""
        for vlan in [None, {}, {"interface": "eth0"}, {"vlan": 100}]:
            with self.subTest(vlan=vlan):
                ConflictChecker._checkVlanInRange(self._polcls(), vlan, "nohost")


class VlanIPsAndDuplicatesTest(unittest.TestCase):
    """_getVlanIPs returns one entry per port and _checkDuplicateIPs rejects same-subnet IPs in one request."""

    def test_get_vlan_ips(self):
        """One entry per VLAN port, IPs optional, ports without VLAN skipped (#890, bef6502)."""
        cc = _checker()
        hostitems = {
            "Eth1": _port(vlan=100, ipv4="10.0.0.1/24"),
            "Eth2": _port(vlan=101, ipv4="10.0.0.2/24", ipv6="fc00::2/64"),
            "Eth3": _port(vlan=102),
            "Eth4": _port(ipv4="10.0.0.4/24"),
        }
        self.assertEqual(
            cc._getVlanIPs(hostitems),
            [
                {"interface": "Eth1", "vlan": 100, "ipv4-address": "10.0.0.1/24"},
                {"interface": "Eth2", "vlan": 101, "ipv4-address": "10.0.0.2/24", "ipv6-address": "fc00::2/64"},
                {"interface": "Eth3", "vlan": 102},
            ],
        )

    def test_get_vlan_ips_bandwidth(self):
        """bwstats adds bandwidth only for capped/bestEffort service types (#958, 4264841)."""
        cc = _checker()
        hostitems = {"Eth1": _port(vlan=100, bw=500), "Eth2": _port(vlan=101, bw=500, bwtype="other"), "Eth3": _port(vlan=102, bw=2, bwtype="bestEffort")}
        out = {item["interface"]: item.get("bandwidth") for item in cc._getVlanIPs(hostitems, bwstats=True)}
        self.assertEqual(out, {"Eth1": 500, "Eth2": None, "Eth3": 2})
        self.assertNotIn("bandwidth", cc._getVlanIPs(hostitems)[0])

    def test_duplicate_ips_same_subnet(self):
        """Two IPs in the same subnet on one device in one request raise (#890, #891, bef6502)."""
        cc = _checker()
        cases = [
            [{"ipv6-address": "fc00:0:100:22::5/64"}, {"ipv6-address": "fc00:0:100:22::6/64"}],
            [{"ipv4-address": "10.0.0.1/24"}, {"ipv4-address": "10.0.0.2/24"}],
            [{"ipv4-address": "10.1.0.1/24"}, {}, {"ipv4-address": "10.1.0.200/24"}],
        ]
        for nStats in cases:
            with self.subTest(nStats=nStats), self.assertRaises(OverlapException):
                cc._checkDuplicateIPs(nStats)

    def test_distinct_subnets_pass(self):
        """Separate subnets, single entries and empty input pass (#890, #891, 05d678d)."""
        cc = _checker()
        cases = [
            [{"ipv6-address": "fc00:0:100:22::5/64"}, {"ipv6-address": "fc00:0:100:23::5/64"}],
            [{"ipv4-address": "10.0.0.1/24", "ipv6-address": "fc00:1::1/64"}, {"ipv4-address": "10.0.1.1/24", "ipv6-address": "fc00:2::1/64"}],
            [{"ipv6-address": "fc00:0:100:22::5/64"}],
            [{}, {}],
            [],
            None,
        ]
        for nStats in cases:
            with self.subTest(nStats=nStats):
                cc._checkDuplicateIPs(nStats)


class VlanSwappingTest(unittest.TestCase):
    """Different VLANs on one device need labelswapping enabled."""

    def test_get_vlans(self):
        """_getVlans returns unique VLANs in port order (#774, 312d12f)."""
        hostitems = {"Eth1": _port(vlan=100), "Eth2": _port(vlan=101), "Eth3": _port(vlan=100), "Eth4": _port(ipv4="10.0.0.1/24")}
        self.assertEqual(ConflictChecker._getVlans(hostitems), [100, 101])

    def test_swapping(self):
        """Multiple VLANs raise unless labelswapping is true; unknown section and single VLAN pass (#774, 312d12f)."""
        cases = [
            ("no option, two vlans", NoOptionError("x"), [100, 101], True),
            ("false, two vlans", False, [100, 101], True),
            ("true, two vlans", True, [100, 101], False),
            ("no section, two vlans", NoSectionError("x"), [100, 101], False),
            ("no option, one vlan", NoOptionError("x"), [100], False),
            ("no option, no vlans", NoOptionError("x"), [], False),
        ]
        for name, confval, vlans, raises in cases:
            with self.subTest(name):
                cc = _checker()
                if isinstance(confval, Exception):
                    cc.config.get.side_effect = confval
                else:
                    cc.config.get.return_value = confval
                if raises:
                    with self.assertRaises(OverlapException):
                        cc._checkVlanSwapping(vlans, SW)
                else:
                    cc._checkVlanSwapping(vlans, SW)


class IPInputShapesTest(unittest.TestCase):
    """IP helpers accept a single value, a list/tuple/set, or None."""

    def test_normalize_ip(self):
        """_normalize_ip turns any accepted input into a list (#965, 6352eeb)."""
        cases = [
            (None, []),
            ("10.0.0.1/24", ["10.0.0.1/24"]),
            (["a", "b"], ["a", "b"]),
            (("a", "b"), ["a", "b"]),
            ({"a"}, ["a"]),
            ([], []),
            ("", [""]),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(_normalize_ip(value), expected)

    def test_ip_overlap(self):
        """_ipOverlap compares every pair from list/tuple/str inputs; None and empty give False (#965, 6352eeb)."""
        cases = [
            (["2001:db8:1::/64", "2001:db8:2::/64"], "2001:db8:2::/64", "ipv6", True),
            (("2001:db8:1::/64",), ["2001:db8:2::1/64"], "ipv6", False),
            ("2001:db8:2::/48", ("2001:db8:3::/64", "2001:db8:2:5::/64"), "ipv6", True),
            ("10.0.0.1/24", "10.0.0.200/24", "ipv4", True),
            ("10.0.0.1/24", "10.0.1.1/24", "ipv4", False),
            (None, "10.0.0.1/24", "ipv4", False),
            (["10.0.0.1/24"], None, "ipv4", False),
            ("", "10.0.0.1/24", "ipv4", False),
            ([], [], "ipv4", False),
        ]
        for ip1, ip2, iptype, expected in cases:
            with self.subTest(ip1=ip1, ip2=ip2):
                self.assertIs(ConflictChecker._ipOverlap(ip1, ip2, iptype), expected)

    def test_check_overlap(self):
        """checkOverlap finds a value inside the range for str, list and None inputs (#965, 6352eeb)."""
        pool = ["10.0.0.0/16", "2001:db8::/32"]
        cases = [
            ("10.0.5.1/24", "ipv4", True),
            (["10.1.0.1/24", "10.0.5.1/24"], "ipv4", True),
            (("10.1.0.1/24",), "ipv4", False),
            (None, "ipv4", False),
            (["2001:db8:5::/64"], "ipv6", True),
        ]
        for ipval, iptype, expected in cases:
            with self.subTest(ipval=ipval):
                pool4 = [p for p in pool if (":" in p) == (iptype == "ipv6")]
                self.assertEqual(ConflictChecker.checkOverlap(pool4, ipval, iptype), expected)


class RSTOverlapTest(unittest.TestCase):
    """Routes conflict only when both routeFrom and routeTo overlap in a time-overlapping delta."""

    def test_get_rst_ips(self):
        """_getRSTIPs extracts nextHop, routeFrom and routeTo per IP family (#754, dc2df57)."""
        hostitems = _rst("2001:db8::1/64", "2001:db8:a::/64", "2001:db8:b::/64")
        hostitems.update(_rst(routeTo="10.0.0.0/24", iptype="ipv4"))
        self.assertEqual(
            ConflictChecker._getRSTIPs(hostitems),
            {"ipv6": {"nextHop": "2001:db8::1/64", "routeFrom": "2001:db8:a::/64", "routeTo": "2001:db8:b::/64"}, "ipv4": {"routeTo": "10.0.0.0/24"}},
        )
        self.assertEqual(ConflictChecker._getRSTIPs({}), {})

    def test_rst_ip_overlap(self):
        """Both routeFrom and routeTo overlapping raises; one side only passes (#754, dc2df57, #791, #932)."""
        cc = _checker()
        old = {"routeFrom": "2001:db8:a::/64", "routeTo": "2001:db8:b::/64"}
        with self.assertRaises(OverlapException):
            cc._checkRSTIPOverlap({"routeFrom": "2001:db8:a::/64", "routeTo": "2001:db8:b::/64"}, old, "ipv6")
        for name, new in [
            ("from only", {"routeFrom": "2001:db8:a::/64", "routeTo": "2001:db8:c::/64"}),
            ("to only", {"routeFrom": "2001:db8:c::/64", "routeTo": "2001:db8:b::/64"}),
            ("from only, no to", {"routeFrom": "2001:db8:a::/64"}),
            ("empty", {}),
        ]:
            with self.subTest(name):
                cc._checkRSTIPOverlap(new, old, "ipv6")

    def test_compare_with_old_config(self):
        """Old rst deltas conflict only on the same host in an overlapping window (#754, dc2df57, #339, #340)."""
        cc = _checker()
        cc.checkmethod = "rst"
        route = _rst(routeFrom="2001:db8:a::/64", routeTo="2001:db8:b::/64")
        new = _conn(T0, T0 + 2 * DAY, {SW: route})
        nStats = cc._getRSTIPs(route)
        with self.assertRaises(OverlapException):
            cc._comparewithOldConfig(nStats, new, SW, {"rst": {"old": _conn(T0 + DAY, T0 + 3 * DAY, {SW: _rst(routeFrom="2001:db8:a::/64", routeTo="2001:db8:b::/64")})}})
        passing = [
            ("disjoint", {"rst": {"old": _conn(T0 + 2 * DAY, T0 + 3 * DAY, {SW: _rst(routeFrom="2001:db8:a::/64", routeTo="2001:db8:b::/64")})}}),
            ("other host", {"rst": {"old": _conn(T0, T0 + 2 * DAY, {"sw1": _rst(routeFrom="2001:db8:a::/64", routeTo="2001:db8:b::/64")})}}),
            ("same id", {"rst": {"new": _conn(T0, T0 + 2 * DAY, {SW: _rst(routeFrom="2001:db8:a::/64", routeTo="2001:db8:b::/64")})}}),
            ("one side", {"rst": {"old": _conn(T0, T0 + 2 * DAY, {SW: _rst(routeFrom="2001:db8:a::/64", routeTo="2001:db8:c::/64")})}}),
        ]
        for name, old in passing:
            with self.subTest(name):
                cc._comparewithOldConfig(nStats, new, SW, old)

    def test_compare_next_hop_overlap(self):
        """Same nextHop subnet in an overlapping rst delta raises (#754, dc2df57)."""
        cc = _checker()
        cc.checkmethod = "rst"
        new = _conn(T0, T0 + 2 * DAY, {SW: _rst(nextHop="2001:db8::2/64")})
        old = {"rst": {"old": _conn(T0, T0 + 2 * DAY, {SW: _rst(nextHop="2001:db8::1/64")})}}
        with self.assertRaises(OverlapException):
            cc._comparewithOldConfig(cc._getRSTIPs(new[SW]), new, SW, old)

    def test_system_ip_overlap(self):
        """IP set on the system but not by any delta raises; IP known in both passes (#754, #339, #340)."""
        used = {"usedIPs": {"system": {SW: {"ipv4": ["10.0.0.1/24"], "ipv6": ["fc00::1/64"]}}, "deltas": {SW: {"ipv6": ["fc00::1/64"]}}}}
        with self.assertRaises(OverlapException):
            ConflictChecker._checkSystemIPOverlap({"ipv4-address": "10.0.0.1/24"}, SW, used)
        for nStats, host in [({"ipv6-address": "fc00::1/64"}, SW), ({"ipv4-address": "10.0.0.2/24"}, SW), ({"ipv4-address": "10.0.0.1/24"}, "sw1"), ({}, SW)]:
            with self.subTest(nStats=nStats, host=host):
                ConflictChecker._checkSystemIPOverlap(nStats, host, used)
        ConflictChecker._checkSystemIPOverlap({"ipv4-address": "10.0.0.1/24"}, SW, {})


class RemainingBandwidthTest(unittest.TestCase):
    """Bandwidth of time-overlapping deltas on the same port counts against the port capacity."""

    def _polcls(self, hostcap=1000, switchbw=None):
        """Policy class stub with a host capacity and optional switch port bandwidth."""
        hosts = {DTN: {"hostinfo": {"NetInfo": {"interfaces": {"eth0": {"bwParams": {"maximumCapacity": hostcap}}}}}}}
        switch = SimpleNamespace(getSwitchPort=lambda _host, _port: {"bandwidth": switchbw} if switchbw else {})
        return SimpleNamespace(hosts=hosts, switch=switch)

    def _old(self, start, end, host=DTN, port="eth0", **kwargs):
        """Old config with one vsw delta on the given host, port and window."""
        return {"vsw": {"old": _conn(start, end, {host: {port: _port(vlan=1500, **kwargs)}})}}

    def test_host_over_capacity(self):
        """Host port 1000 with 500 used in an overlapping window rejects a new 600 request (#958, 4264841)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {DTN: {"eth0": _port(vlan=1501, bw=600)}})
        with self.assertRaises(OverlapException):
            cc._checkRemainingBandwidth(self._polcls(), DTN, new[DTN], new, self._old(T0 + DAY, T0 + 3 * DAY, bw=500))

    def test_host_within_capacity(self):
        """No time overlap, other port, other host or enough capacity pass (#958, 4264841)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {DTN: {"eth0": _port(vlan=1501, bw=600)}})
        cases = [
            ("disjoint", self._old(T0 + 2 * DAY, T0 + 3 * DAY, bw=500)),
            ("other port", self._old(T0, T0 + 2 * DAY, port="eth1", bw=500)),
            ("other host", self._old(T0, T0 + 2 * DAY, host="dtn2", bw=500)),
            ("fits", self._old(T0, T0 + 2 * DAY, bw=400)),
        ]
        for name, old in cases:
            with self.subTest(name):
                cc._checkRemainingBandwidth(self._polcls(), DTN, new[DTN], new, old)

    def test_switch_over_capacity(self):
        """Switch port bandwidth is the limit when the device is not an agent host (#958, 4264841)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {SW: {"Ethernet1/1": _port(vlan=1501, bw=600)}})
        old = self._old(T0, T0 + 2 * DAY, host=SW, port="Ethernet1/1", bw=500)
        with self.assertRaises(OverlapException):
            cc._checkRemainingBandwidth(self._polcls(switchbw=1000), SW, new[SW], new, old)
        cc._checkRemainingBandwidth(self._polcls(switchbw=1100), SW, new[SW], new, old)

    # Known bug at HEAD: old delta port without a capped hasService, same host/port, overlapping -> KeyError 'bandwidth' in the debug log line. Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_old_port_without_bandwidth(self):
        """An overlapping old delta port with no capped service adds 0 used bandwidth instead of failing (#958, 4264841)."""
        cc = _checker()
        new = _conn(T0, T0 + 2 * DAY, {DTN: {"eth0": _port(vlan=1501, bw=600)}})
        self.assertEqual(cc._bwOverlapCalculation(DTN, "eth0", new, self._old(T0, T0 + 2 * DAY)), 0)


if __name__ == "__main__":
    unittest.main()
