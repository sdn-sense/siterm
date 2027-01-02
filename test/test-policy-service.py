"""Regression tests for PolicyService model parsing, defaults and delta state handling, StateMachine.committing and time helpers.

No SiteFE instance, config, or database required.
"""

import os
import tempfile
import time
import unittest
from unittest import mock

from rdflib import Graph, Literal, URIRef
from SiteRMLibs.MainUtilities import getUTCnow, normalizePipeStrings

# PolicyService and StateMachine load the startup config, Git config and DB at import; stub them.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    ):
        from SiteFE.PolicyService import policyService as polmod
        from SiteFE.PolicyService.policyService import PolicyService
        from SiteFE.PolicyService.stateMachine import StateMachine
        from SiteRMLibs.CustomExceptions import TooManyArgumentalValues, UnrecognizedDeltaOption  # pylint: disable=ungrouped-imports

# pylint: disable=protected-access

MRS = "http://schemas.ogf.org/mrs/2013/12/topology#"
NML = "http://schemas.ogf.org/nml/2013/03/base#"
SITE = "urn:ogf:network:ultralight.org:2013"
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "multiple-connections.ntriples")
DEFBW = {
    "availableCapacity": 1000,
    "granularity": 100,
    "maximumCapacity": 1000,
    "priority": 0,
    "reservableCapacity": 1000,
    "type": "bestEffort",
    "unit": "mbps",
}


def _policy():
    """PolicyService with only parsing/defaulting state populated."""
    pol = PolicyService.__new__(PolicyService)
    pol.logger = mock.MagicMock()
    pol.prefixes = {"mrs": MRS, "nml": NML, "site": SITE, "main": f"{SITE}:service+vsw"}
    pol.bidPorts = {}
    pol.scannedPorts = {}
    pol.scannedRoutes = []
    pol.singleport = False
    pol.hosts = {}
    pol.startend = {"default": {"start": 1, "end": 2}}
    pol.defaultBW = dict(DEFBW)
    return pol


class IdentifyGlobalStateTest(unittest.TestCase):
    """identifyglobalstate folds subdelta network states into one top level state."""

    def test_truth_table(self):
        """Empty, all/mixed activated, error and unknown inputs map to the expected state (#966 cb59dcb, #988 3ba8399, #961, #317, #336)."""
        cases = [
            ([], "deactivated"),
            (["activated"], "activated"),
            (["activated", "activated"], "activated"),
            (["activated", "deactivated"], "activating"),
            (["activated", "activating"], "activating"),
            (["activated", "activate-error"], "activate-error"),
            (["activate-error", "deactivate-error"], "activate-error"),
            (["deactivated", "deactivate-error"], "deactivate-error"),
            (["deactivated", "deactivated"], "deactivated"),
            (["deactivated", "deactivating"], "deactivating"),
            (["activating"], "unknown"),
            (["bogus"], "unknown"),
        ]
        for states, expected in cases:
            with self.subTest(states=states):
                self.assertEqual(PolicyService.identifyglobalstate(states), expected)


class TopLevelDeltaStateTest(unittest.TestCase):
    """topLevelDeltaState sets vsw _params.networkstatus from port states only."""

    def test_empty_output(self):
        """newActive output without vsw does not raise (#335, #336, 9f2da1f)."""
        pol = _policy()
        pol.newActive = {"output": {}}
        pol.topLevelDeltaState()
        self.assertEqual(pol.newActive, {"output": {}})

    def test_hasservice_status_ignored(self):
        """networkstatus nested under hasService does not affect the global state (#335, #336, 9f2da1f)."""
        pol = _policy()
        port = {"_params": {"networkstatus": "activated"}, "hasService": {"_params": {"networkstatus": "activate-error"}}}
        pol.newActive = {"output": {"vsw": {"conn1": {"_params": {"networkstatus": "old"}, "host1": {"port1": port}}, "conn2": {"host1": {"port2": {}}}}}}
        pol.topLevelDeltaState()
        self.assertEqual(pol.newActive["output"]["vsw"]["conn1"]["_params"]["networkstatus"], "activated")
        self.assertNotIn("_params", pol.newActive["output"]["vsw"]["conn2"])


class SetTimeTest(unittest.TestCase):
    """__setTime keeps lifetimes per resource uri once assigned."""

    def test_times_kept_per_uri(self):
        """A uri keeps its first assigned times after the default changes; a new uri gets the new default (474278c)."""
        pol = _policy()
        first = pol._PolicyService__setTime({}, "urn:U")
        self.assertEqual((first["start"], first["end"], first["uri"]), (1, 2, "urn:U:lifetime"))
        pol.startend["default"] = {"start": 5, "end": 6}
        again = pol._PolicyService__setTime({}, "urn:U")
        self.assertEqual((again["start"], again["end"]), (1, 2))
        other = pol._PolicyService__setTime({}, "urn:V")
        self.assertEqual((other["start"], other["end"]), (5, 6))

    def test_explicit_times_kept(self):
        """Times already present in the request are not overwritten by defaults (474278c)."""
        pol = _policy()
        out = pol._PolicyService__setTime({"start": 10, "end": 20, "uri": "urn:X:life"}, "urn:X")
        self.assertEqual(out, {"start": 10, "end": 20, "uri": "urn:X:life"})
        self.assertEqual(pol.startend["urn:X"], {"start": 10, "end": 20})


class DefaultBandwidthTest(unittest.TestCase):
    """Missing or best effort bandwidth services get the site default bandwidth."""

    def test_get_def_bandwidth(self):
        """Missing type and bestEffort take defaultBW; guaranteedCapped keeps its own values (#714 cce85c7, #708, #712 6426ba9, #715)."""
        pol = _policy()
        cases = [
            ({}, DEFBW),
            ({"maximumCapacity": 0}, DEFBW),
            ({"type": "bestEffort", "maximumCapacity": 0, "unit": "bps"}, DEFBW),
            ({"type": "guaranteedCapped", "maximumCapacity": 500, "unit": "bps"}, dict(DEFBW, type="guaranteedCapped", maximumCapacity=500, unit="bps")),
        ]
        for current, expected in cases:
            with self.subTest(current=current):
                out = pol._PolicyService__getDefBandwidth("urn:p1", dict(current))
                self.assertEqual(out, dict(expected, uri="urn:p1:service+bw"))

    def test_existing_service_uri_kept(self):
        """An explicit service uri is kept (b051f3c, 7b2f659)."""
        pol = _policy()
        out = pol._PolicyService__getDefBandwidth("urn:p1", {"uri": "urn:p1:service+custom"})
        self.assertEqual(out["uri"], "urn:p1:service+custom")

    def test_vsw_ports_get_time_and_bw(self):
        """vsw ports with hasService missing or {} get existsDuring and a non-zero default bandwidth (#714 cce85c7, #708, #712 6426ba9, #715)."""
        pol = _policy()
        conn = f"{SITE}:sw1:service+vsw:conn+abc"
        out = {
            "vsw": {
                conn: {
                    "_params": {},
                    "sw1": {"p1": {"uri": f"{SITE}:sw1:p1:vlanport+10"}},
                    "host1": {"eth0": {"uri": f"{SITE}:host1:eth0:vlanport+10", "hasService": {}}},
                }
            }
        }
        out = pol._addDefaultTimeBW(out, "vsw")
        self.assertEqual(out["vsw"][conn]["_params"]["existsDuring"], {"start": 1, "end": 2, "uri": f"{conn}:lifetime"})
        for dev, port in (("sw1", "p1"), ("host1", "eth0")):
            with self.subTest(port=port):
                entry = out["vsw"][conn][dev][port]
                self.assertEqual(entry["hasService"]["uri"], f"{entry['uri']}:service+bw")
                self.assertEqual(entry["hasService"]["maximumCapacity"], 1000)
                self.assertEqual(entry["_params"]["existsDuring"]["start"], 1)

    def test_rst_routes_get_time_and_bw(self):
        """rst route entries resolve the subnet via belongsToRoutingTable and get existsDuring and hasService (#778 39d9dd5)."""
        pol = _policy()
        subnet = f"{SITE}:sw1:service+vsw:conn+abc-123:vlan+10"
        route = f"{SITE}:sw1:service+rst-ipv4:rt-table+abc-123:route+1"
        out = {
            "SubnetMapping": {"sw1": {"providesSubnet": {subnet: {"": ""}}}},
            "rst": {route: {"sw1": {"ipv4": {"belongsToRoutingTable": f"{SITE}:sw1:service+rst-ipv4:rt-table+abc-123"}}}},
        }
        entry = pol._addDefaultTimeBW(out, "rst")["rst"][route]["sw1"]["ipv4"]
        self.assertEqual(entry["_params"]["existsDuring"], {"start": 1, "end": 2, "uri": f"{subnet}:lifetime"})
        self.assertEqual(entry["hasService"]["uri"], f"{subnet}:service+bw")
        self.assertEqual(entry["hasService"]["maximumCapacity"], 1000)


class FindSubUriTest(unittest.TestCase):
    """_findsuburi maps a routing table uri to the vsw subnet with the same uuid."""

    def test_lookup(self):
        """Subnet key containing the routing table uuid is found; None, no-uuid and unknown uuid return None (#778, be4210f, e3249e7)."""
        subnet = f"{SITE}:sw1:service+vsw:conn+abc-123:vlan+10"
        out = {"SubnetMapping": {"sw1": {"providesSubnet": {f"{SITE}:sw1:service+vsw:conn+other:vlan+11": {}, subnet: {"": ""}}}}}
        cases = [
            (f"{SITE}:sw1:service+rst-ipv4:rt-table+abc-123", "sw1", subnet),
            (f"{SITE}:sw1:service+rst-ipv4:rt-table+zzz", "sw1", None),
            (f"{SITE}:sw1:service+rst-ipv4:rt-table+abc-123", "sw2", None),
            (f"{SITE}:sw1:service+rst-ipv4:uuid", "sw1", None),
            (None, "sw1", None),
            ("", "sw1", None),
        ]
        for uri, host, expected in cases:
            with self.subTest(uri=uri, host=host):
                self.assertEqual(PolicyService._findsuburi(out, uri, host), expected)


class GetRouteTest(unittest.TestCase):
    """getRoute parses route values; list types become python lists."""

    def test_prefix_lists_and_next_hop(self):
        """*-prefix-list values split on comma into lists; ipv6-address nextHop stays a str (#965 dfd0d9a 14f58b5)."""
        route = URIRef(f"{SITE}:sw1:service+rst-ipv6:route+1")
        gIn = Graph()
        items = {
            "routeFrom": ("ipv6-prefix-list", "fd00:1::/64,fd00:2::/64"),
            "routeTo": ("ipv4-prefix-list", "10.0.0.0/24"),
            "nextHop": ("ipv6-address", "fd00::1"),
        }
        for rtype, (mtype, mval) in items.items():
            node = URIRef(f"{route}:{rtype}")
            gIn.add((route, URIRef(f"{MRS}{rtype}"), node))
            gIn.add((node, URIRef(f"{MRS}type"), Literal(mtype)))
            gIn.add((node, URIRef(f"{MRS}value"), Literal(mval)))
        pol = _policy()
        out = {}
        pol.getRoute(gIn, route, out)
        got = out["hasRoute"][str(route)]
        self.assertEqual(got["routeFrom"]["ipv6-prefix-list"]["value"], ["fd00:1::/64", "fd00:2::/64"])
        self.assertEqual(got["routeTo"]["ipv4-prefix-list"]["value"], ["10.0.0.0/24"])
        self.assertEqual(got["nextHop"]["ipv6-address"]["value"], "fd00::1")
        self.assertIs(type(got["nextHop"]["ipv6-address"]["value"]), str)
        self.assertEqual(got["nextHop"]["ipv6-address"]["key"], f"{route}:nextHop")


class PipeNormalizeTest(unittest.TestCase):
    """Multi-valued type strings are joined in a stable sorted order."""

    def test_has_network_type_order(self):
        """Two mrs:type literals in either insertion order give 'ipv6-address|unverifiable' (#686 95e09cc)."""
        port = URIRef(f"{SITE}:host1:eth0:vlanport+10")
        addr = URIRef(f"{port}:ipv6-address+fd00::1_64")
        for order in (("ipv6-address", "unverifiable"), ("unverifiable", "ipv6-address")):
            with self.subTest(order=order):
                gIn = Graph()
                gIn.add((port, URIRef(f"{MRS}hasNetworkAddress"), addr))
                for mtype in order:
                    gIn.add((addr, URIRef(f"{MRS}type"), Literal(mtype)))
                gIn.add((addr, URIRef(f"{MRS}value"), Literal("fd00::1/64")))
                out = {}
                _policy()._hasNetwork(gIn, port, out)
                vals = out["hasNetworkAddress"]["ipv6-address"]
                self.assertEqual(vals["type"], "ipv6-address|unverifiable")
                self.assertEqual(vals["value"], "fd00::1/64")

    def test_normalize_pipe_strings(self):
        """Pipe strings inside dicts, lists and tuples are sorted; other values unchanged (#686 95e09cc)."""
        cases = [
            ({"a": ["b|a", ("d|c",)], "x": 1}, {"a": ["a|b", ("c|d",)], "x": 1}),
            ("z|y|x", "x|y|z"),
            ("plain", "plain"),
            ("", ""),
            (None, None),
            (5, 5),
            ([], []),
        ]
        for inp, expected in cases:
            with self.subTest(inp=inp):
                self.assertEqual(normalizePipeStrings(inp), expected)


class ParseL2RequestTest(unittest.TestCase):
    """parsel2Request keeps every vsw connection with its own ports and labels."""

    def test_multiple_connections(self):
        """Two connections in one delta each get their own port and hasLabel vlan (#41, #127, #369, #69)."""
        gIn = Graph()
        gIn.parse(FIXTURE, format="nt")
        out = _policy().parsel2Request(gIn, {}, "s0")
        conn = f"{SITE}:service+vsw:conn+4078ad44-2d1c-42f6-8463-e1df44005e9b:resource+links-Connection_"
        self.assertEqual(sorted(out["vsw"]), [f"{conn}1:vlan+3610", f"{conn}2:vlan+3617"])
        for idx, vlan in ((1, 3610), (2, 3617)):
            with self.subTest(vlan=vlan):
                hosts = out["vsw"][f"{conn}{idx}:vlan+{vlan}"]["s0"]
                # Site prefix ends at the domain year, so port entries nest under s0 -> 1_x -> device.
                for port in (hosts["1_1"]["pw-losa2-1"], hosts["1_2"]["sdn-dtn-1-7.tier2"]):
                    self.assertTrue(port["uri"].endswith(f":vlanport+{vlan}"))
                    self.assertEqual(port["hasLabel"]["value"], vlan)
                    self.assertEqual(port["hasLabel"]["labeltype"], "ethernet#vlan")
                    self.assertEqual(port["hasLabel"]["uri"], f"{port['uri']}:label+{vlan}")


class RefreshHostsTest(unittest.TestCase):
    """_refreshHosts updates the shared hosts dict in place."""

    def test_in_place_update(self):
        """Hosts dict keeps its identity, drops removed hosts, updates existing and adds new ones (#423, #425, b25a6bc)."""
        pol = _policy()
        pol.dbI = mock.MagicMock()
        pol.switch = mock.MagicMock()
        hosts = {"h1": {"hostname": "h1", "hostinfo": {"v": "old"}}, "h2": {"hostname": "h2", "hostinfo": {}}}
        pol.hosts = hosts
        dbHosts = {"h1": {"hostname": "h1", "hostinfo": "/h1.json", "updatedate": 2}, "h3": {"hostname": "h3", "hostinfo": "/h3.json"}}
        files = {"/h1.json": {"v": "new"}, "/h3.json": {"v": "h3"}}
        with (
            mock.patch.object(polmod, "getAllHosts", return_value=dbHosts),
            mock.patch.object(polmod, "getFileContentAsJson", side_effect=files.get),
        ):
            pol._refreshHosts()
        self.assertIs(pol.hosts, hosts)
        self.assertEqual(sorted(hosts), ["h1", "h3"])
        self.assertEqual(hosts["h1"]["hostinfo"], {"v": "new"})
        self.assertEqual(hosts["h1"]["updatedate"], 2)
        self.assertEqual(hosts["h3"]["hostinfo"], {"v": "h3"})
        pol.switch.getinfo.assert_called_once_with()


class GetUTCnowTest(unittest.TestCase):
    """getUTCnow offsets accept timedelta keys plus months/years and ignore unknown keys."""

    def test_offsets(self):
        """days/months/years offsets are applied and unknown keys ignored (#712 6426ba9)."""
        day = 86400
        cases = [
            ({}, 0),
            ({"days": 1, "bogus": 5}, day),
            ({"months": 1}, 30 * day),
            ({"years": 1}, 365 * day),
            ({"days": 1, "months": 1}, 31 * day),
            ({"hours": 2, "minutes": 30}, 9000),
        ]
        for kwargs, offset in cases:
            with self.subTest(kwargs=kwargs):
                now = int(time.time())
                self.assertAlmostEqual(getUTCnow(**kwargs), now + offset, delta=2)


class CommittingTest(unittest.TestCase):
    """StateMachine.committing waits for activating deltas before committing new ones."""

    @staticmethod
    def _run(activating):
        """Run committing() with the given activating deltas and return the result and patched calls."""
        committing = [{"uid": "d1", "state": "committing"}, {"uid": "d2", "state": "committing"}]
        dbObj = mock.MagicMock()
        dbObj.get.side_effect = lambda _table, search: {"activating": activating, "committing": committing}[search[0][1]]
        sm = StateMachine.__new__(StateMachine)
        sm.logger = mock.MagicMock()
        with mock.patch.object(sm, "stateChangerDelta") as state, mock.patch.object(sm, "modelstatechanger") as model:
            ret = sm.committing(dbObj)
        return ret, state, model

    def test_recent_activating_waits(self):
        """A recently activating delta blocks commit without an error (#710, #709, f527399)."""
        ret, state, model = self._run([{"uid": "a1", "updatedate": getUTCnow()}])
        self.assertIsNone(ret)
        state.assert_not_called()
        model.assert_not_called()

    def test_stuck_activating_reports(self):
        """A delta activating for more than 180s returns a refusal message (#710, #709, f527399)."""
        ret, state, _model = self._run([{"uid": "a1", "updatedate": getUTCnow() - 600}])
        self.assertIsInstance(ret, str)
        self.assertIn("a1", ret)
        state.assert_not_called()

    def test_commits_when_idle(self):
        """With no activating deltas each committing delta goes to committed and modadd add (#710, #709, f527399)."""
        ret, state, model = self._run([])
        self.assertIsNone(ret)
        self.assertEqual([c.args[1] for c in state.call_args_list], ["committed", "committed"])
        self.assertEqual([c.kwargs["uid"] for c in state.call_args_list], ["d1", "d2"])
        self.assertEqual([(c.args[1], c.kwargs["uid"]) for c in model.call_args_list], [("add", "d1"), ("add", "d2")])


class ModelErrorTypeTest(unittest.TestCase):
    """Model and delta errors raise specific SiteRM exceptions that the targeted except clauses do not swallow."""

    def setUp(self):
        """PolicyService stub and a port with two isAlias peers."""
        self.pol = _policy()
        self.graph = Graph()
        self.port = URIRef(f"{SITE}:sw1:port+1")
        for peer in ("a", "b"):
            self.graph.add((self.port, URIRef(f"{NML}isAlias"), URIRef(f"{SITE}:peer:{peer}")))

    def test_multiple_isalias(self):
        """Two isAlias values on one port raise TooManyArgumentalValues, not a bare Exception."""
        with self.assertRaises(TooManyArgumentalValues):
            self.pol.getisAlias(self.graph, self.port)

    def test_query_not_multiple(self):
        """queryGraph with allowMultiple=False and several matches raises TooManyArgumentalValues."""
        with self.assertRaises(TooManyArgumentalValues):
            PolicyService.queryGraph(self.graph, self.port, search=URIRef(f"{NML}isAlias"), allowMultiple=False)

    def test_unknown_delta_action(self):
        """deltaToModel with an action other than addition or reduction raises UnrecognizedDeltaOption."""
        with tempfile.NamedTemporaryFile("w", suffix=".nt", delete=False) as fd:
            fd.write(f'<{SITE}:a> <{NML}name> "x" .\n')
        self.addCleanup(os.unlink, fd.name)
        with self.assertRaises(UnrecognizedDeltaOption):
            self.pol.deltaToModel(self.graph, fd.name, "modify")


if __name__ == "__main__":
    unittest.main()
