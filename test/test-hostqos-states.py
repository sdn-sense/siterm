# pylint: disable=line-too-long,protected-access
"""Unit tests for host QoS states and delta checks in PolicyService, ConflictChecker and the SNMPMonitoring QoS metrics.

Self-contained: reuses the fixtures of test-hostqos (in-memory SQLite, fake site state and PolicyService). No SiteFE instance required.

Run:
    cd test
    TZ=UTC python3 -m unittest test-hostqos-states
"""

import copy
import importlib
import re
import unittest
from types import SimpleNamespace
from unittest import mock

from prometheus_client import CollectorRegistry, generate_latest
from rdflib import RDF, Graph, Literal, URIRef

# test-hostqos sets DATABASE_URL and imports the SiteFE modules with their heavy dependencies mocked.
fixtures = importlib.import_module("test-hostqos")

# pylint: disable=wrong-import-position,wrong-import-order
from SiteFE.Intents.hostqos import withoutStates
from SiteRMLibs.CustomExceptions import OverlapException  # skipcq: FLK-E402
from SiteRMLibs.DBModels import REGISTRY, Base  # skipcq: FLK-E402

# test-hostqos imports snmpmon under a mocked easysnmp and leaves it out of sys.modules.
SNMPMON = fixtures.ActiveWrapper.__init__.__globals__
NODEINFO = fixtures.NodeInfo.addNodeInfo.__globals__
NOW = fixtures.NOW


def checker():
    """ConflictChecker without __init__."""
    out = fixtures.ConflictChecker.__new__(fixtures.ConflictChecker)
    out.logger, out.newid, out.oldid, out.checkmethod = mock.Mock(), "", "", ""
    return out


def polcls(hosts=None):
    """The PolicyService attributes ConflictChecker reads."""
    return SimpleNamespace(hosts=hosts or fixtures.siteState().hosts, prefixes=dict(fixtures.PREFIXES))


def stored(graph, hosts):
    """Parse a delta or model graph and record states as PolicyService does: returns the stored output."""
    out = fixtures.parsed(graph, hosts)
    pol = fixtures.policy(hosts)
    pol.currentActive, pol.newActive = {"output": {}}, {"output": out}
    with mock.patch("SiteFE.PolicyService.policyService.getUTCnow", return_value=NOW):
        pol._hostQoSStates({})
    return out


def rewritten(output, hosts):
    """Write output into a model as LookUpService does and parse it back."""
    model = fixtures.writer(copy.deepcopy(output))
    model.addHostQoSInfo()
    return fixtures.parsed(model.newGraph, hosts)


class StatesTest(unittest.TestCase):
    """recordDeltaStates roll-up of host QoS classes."""

    def setUp(self):
        """Create the deltatimestates table and a PolicyService over the fixture hosts."""
        self.dbI = fixtures.dbinterface()
        Base.metadata.create_all(self.dbI.db.engine, tables=[REGISTRY["deltatimestates"].__table__])
        self.pol = fixtures.policy(fixtures.siteState().hosts, self.dbI)
        patch = mock.patch("SiteFE.PolicyService.policyService.getUTCnow", return_value=NOW)
        patch.start()
        self.addCleanup(patch.stop)
        self.output = fixtures.hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000)
        self.uri = next(iter(self.output["hostqos"]))

    def report(self, host, state, port="enp1", insertdate=NOW):
        """Insert one Agent report."""
        self.dbI.insert("deltatimestates", [{"insertdate": insertdate, "uuid": self.uri, "uuidtype": "hostqos", "hostname": host, "hostport": port, "uuidstate": state}])

    def run_states(self, old, new):
        """Run recordDeltaStates from old to new and return the stored class entry."""
        self.pol.currentActive = {"output": old}
        self.pol.newActive = {"output": new}
        self.pol.recordDeltaStates()
        return self.pol.newActive["output"]["hostqos"][self.uri]

    def test_changed_class_restarts_states(self):
        """A class PATCHed in place (same URI, new rates) drops the old host states and reports of the old content until the Agents apply it."""
        old = copy.deepcopy(self.output)
        params = old["hostqos"][self.uri]["site"]["qos"]["_params"]
        params.update({"hoststates": {"dtn1": {"enp1": "activated"}, "dtn2": {"enp1": "activated"}}, "networkstatus": "activated"})
        self.report("dtn1", "activated")
        entry = self.run_states(old, fixtures.hostqosEntry(["2001:db8:20:1::/64"], 45000, 60000))
        self.assertEqual(entry["site"]["qos"]["_params"]["hoststates"], {})
        self.assertEqual(entry["site"]["qos"]["_params"]["networkstatus"], "deactivated")

    def test_unreported_nic_counts(self):
        """A NIC that carries the class but never reported keeps the class activating."""
        self.report("dtn1", "activated")
        params = self.run_states(copy.deepcopy(self.output), copy.deepcopy(self.output))["site"]["qos"]["_params"]
        self.assertEqual((params["hoststates"], params["networkstatus"]), ({"dtn1": {"enp1": "activated"}}, "activating"))

    def test_rollup_on_class_and_service(self):
        """The roll-up is also stored on the class _params and the hasService _params, so no metric row stays unset."""
        self.report("dtn1", "activated")
        self.report("dtn2", "activated")
        entry = self.run_states(copy.deepcopy(self.output), copy.deepcopy(self.output))
        self.assertEqual(entry["_params"]["networkstatus"], "activated")
        self.assertEqual(entry["site"]["qos"]["hasService"]["_params"]["networkstatus"], "activated")
        reports = fixtures.ActiveWrapper().generateReport({"output": self.pol.newActive["output"]})
        self.assertEqual({item["networkstatus"] for item in reports}, {"activated"})

    def test_newest_report_wins(self):
        """Two reports of one NIC: the newest one is kept."""
        self.report("dtn1", "activate-error", insertdate=NOW - 10)
        self.report("dtn1", "activated")
        params = self.run_states(copy.deepcopy(self.output), copy.deepcopy(self.output))["site"]["qos"]["_params"]
        self.assertEqual(params["hoststates"]["dtn1"], {"enp1": "activated"})


class RoundtripTest(unittest.TestCase):
    """Stored classes and the model LookUpService writes from them must parse back unchanged."""

    def setUp(self):
        """Freeze the ConflictChecker clock at NOW."""
        patch = mock.patch("SiteFE.PolicyService.deltachecks.getUTCnow", return_value=NOW)
        patch.start()
        self.addCleanup(patch.stop)

    def test_roundtrip_without_states(self):
        """parse(delta) with states recorded equals parse(model rewritten from it) without the runtime states."""
        state, _uris, graph = fixtures.deltaGraph(fixtures.qosIntent([fixtures.qclass("atlas", ["2001:db8:20:1::/64", "2001:db8:10:1::/64"], 30000, 60000)]))
        first = stored(graph, state.hosts)
        self.assertEqual(withoutStates(first), withoutStates(rewritten(first, state.hosts)))

    def test_unchanged_not_rechecked(self):
        """checkConflicts of a PolicyService run (newDelta False) skips a stored class the model brings back, and re-checks it once modified."""
        state, uris, graph = fixtures.deltaGraph(fixtures.qosIntent([fixtures.qclass("atlas", ["2001:db8:10:1::/64"], 1000)], host="dtn1"))
        old = stored(graph, state.hosts)
        new = rewritten(old, state.hosts)
        hosts = copy.deepcopy(state.hosts)
        hosts["dtn1"]["updatedate"] = NOW - 100000  # a re-check fails: dtn1 is silent
        checker().checkConflicts(polcls(hosts), copy.deepcopy(new), old, False)
        new["hostqos"][uris[0]]["dtn1"]["qos"]["hasService"]["reservableCapacity"] = 2000
        with self.assertRaisesRegex(OverlapException, "did not report"):
            checker().checkConflicts(polcls(hosts), new, old, False)

    def test_override_keeps_class_unchanged(self):
        """A schedule override of a class survives the model rewrite, so the next run does not re-check the class."""
        state, uris, graph = fixtures.deltaGraph(fixtures.qosIntent([fixtures.qclass("atlas", ["2001:db8:10:1::/64"], 1000)], host="dtn1"))
        pol = fixtures.policy(state.hosts)
        pol.dbI = mock.Mock()
        pol.dbI.get.return_value = [{"id": 1, "instanceid": uris[0], "starttimestamp": NOW - 100, "endtimestamp": NOW + 5000, "insertdate": NOW}]
        active, modified = pol._instanceoverride(fixtures.parsed(graph, state.hosts))
        self.assertTrue(modified)
        self.assertEqual(active["hostqos"][uris[0]]["_params"]["existsDuring"]["end"], NOW + 5000)
        self.assertEqual(active["hostqos"][uris[0]]["dtn1"]["qos"]["_params"]["existsDuring"]["end"], NOW + 5000)
        reparsed = rewritten(active, state.hosts)
        self.assertEqual(withoutStates(active), withoutStates(reparsed))
        hosts = copy.deepcopy(state.hosts)
        hosts["dtn1"]["updatedate"] = NOW - 100000
        checker().checkConflicts(polcls(hosts), reparsed, active, False)


class RawClassTest(unittest.TestCase):
    """ConflictChecker on host QoS classes from raw (SENSE-O) deltas."""

    def setUp(self):
        """Freeze the ConflictChecker clock at NOW and load the fixture hosts."""
        patch = mock.patch("SiteFE.PolicyService.deltachecks.getUTCnow", return_value=NOW)
        patch.start()
        self.addCleanup(patch.stop)
        self.hosts = fixtures.siteState().hosts

    def check(self, graph, newDelta=False):
        """Parse a delta graph and check it as a new delta."""
        return checker().checkConflicts(polcls(), fixtures.parsed(graph, self.hosts), {}, newDelta)

    def test_uncapped_type_rejected(self):
        """A class of type bestEffort or without type is rejected instead of being booked at the default bandwidth."""
        _state, uris, graph = fixtures.deltaGraph(fixtures.qosIntent([fixtures.qclass("atlas", ["2001:db8:10:1::/64"], 30000, 60000)], host="dtn1"))
        bwuri = URIRef(uris[0])
        for newtype in (Literal("bestEffort"), None):
            raw = copy.deepcopy(graph)
            raw.remove((bwuri, fixtures.MRS.type, None))
            if newtype is not None:
                raw.add((bwuri, fixtures.MRS.type, newtype))
            with self.assertRaisesRegex(OverlapException, f"{re.escape(uris[0])}: bandwidth type .* use guaranteedCapped or softCapped"):
                self.check(raw)

    def test_foreign_uri_rejected(self):
        """A class URI outside its hostqos service URI is rejected; the model rewrite would mangle it."""
        _state, uris, graph = fixtures.deltaGraph(fixtures.qosIntent([fixtures.qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000)]))
        old, new = URIRef(uris[0]), URIRef("urn:ogf:network:sense-o:2026:conn+abc:qos+atlas")
        raw = Graph()
        for subj, pred, obj in graph:
            raw.add((new if subj == old else subj, pred, new if obj == old else obj))
        with self.assertRaisesRegex(OverlapException, f"{re.escape(new)}: class URI must start with {re.escape(fixtures.PREFIX)}:service\\+hostqos:"):
            self.check(raw)

    def test_overlapping_prefixes(self):
        """Two raw classes with overlapping prefixes in one config: the second one is prefix-in-use."""
        graph = Graph()
        for uid, prefix in (("u1", "2001:db8:20:1::/64"), ("u2", "2001:db8:20:1::/64")):
            graph += fixtures.deltaGraph(fixtures.qosIntent([fixtures.qclass("atlas", [prefix], 1000)]), uid)[2]
        with self.assertRaisesRegex(OverlapException, "overlaps 2001:db8:20:1::/64"):
            self.check(graph)

    def test_end_in_past(self):
        """A new raw class whose lifetime ended is rejected."""
        conf = fixtures.hostqosEntry(["2001:db8:20:1::/64"], 1000, 1000, uid="n1")
        uri = next(iter(conf["hostqos"]))
        conf["hostqos"][uri]["_params"]["existsDuring"]["end"] = NOW - 10
        with self.assertRaisesRegex(OverlapException, "End date is in past"):
            checker().checkConflicts(polcls(), conf, {}, True)


def nodeWriter():
    """LookUpService host part on an empty graph."""
    node = fixtures.NodeWriter.__new__(fixtures.NodeWriter)
    node.prefixes, node.newGraph, node._addedTriples, node.logger, node.sitename = dict(fixtures.PREFIXES), Graph(), set(), mock.Mock(), fixtures.SITE
    node.switch = SimpleNamespace(getSystemValidPortName=lambda port: port)
    node.hosts, node.usedVlans = {}, {"system": {}}
    return node


class NodeInfoTest(unittest.TestCase):
    """LookUpService host QoS shares and services of the hosts."""

    def test_shares_from_active_classes(self):
        """addNodeInfo books only classes started now on live hosts, and the share lowers the host port capacity in the model."""
        active = fixtures.hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000, uid="now")
        later = fixtures.hostqosEntry(["2001:db8:30::/64"], 30000, 60000, uid="later")
        for entry in later["hostqos"].values():
            entry["_params"]["existsDuring"]["start"] = entry["site"]["qos"]["_params"]["existsDuring"]["start"] = NOW + 100
        active["hostqos"].update(later["hostqos"])
        active["hostqos"].update(fixtures.hostqosEntry(["2001:db8:50::/64"], 30000, 60000, uid="stale")["hostqos"])
        hosts = {name: {**host, "hostname": name} for name, host in fixtures.siteState().hosts.items()}
        node = nodeWriter()
        node.activeDeltas, node.dbI = {"output": active}, mock.Mock()
        node.defineNodeInformation, node.defineHostInfo = mock.Mock(), mock.Mock()
        with mock.patch.dict(NODEINFO, {"getAllHosts": mock.Mock(return_value=hosts), "getFileContentAsJson": lambda info: info, "getUTCnow": mock.Mock(return_value=NOW)}):
            node.addNodeInfo()
        self.assertEqual(node.hostQoSShares, {("dtn1", "enp1"): 21400, ("dtn2", "enp1"): 8500})
        self.assertEqual(node.defineHostInfo.call_count, len(hosts))
        bw = {"maximumCapacity": 100000, "reservableCapacity": 100000, "availableCapacity": 100000, "unit": "mbit", "type": "guaranteedCapped", "granularity": 100}
        node.addAgentConfigtoMRML({"bwParams": bw, "isAlias": "urn:ogf:network:x:sw1:p1"}, ":dtn1:enp1", "dtn1", "enp1")
        svc = URIRef(f"{fixtures.PREFIX}:dtn1:enp1:service+bw")
        self.assertEqual([int(node.newGraph.value(svc, fixtures.MRS[key])) for key in ("maximumCapacity", "reservableCapacity", "availableCapacity")], [100000, 78600, 78600])

    def test_noqos_host_without_service(self):
        """A host with agent.noqos gets no hostqos service in the model; the other hosts do."""
        node = nodeWriter()
        node.config = mock.Mock()
        node.config.get.return_value = "0.0"
        node._addNodeMetadata = mock.Mock()
        hosts = fixtures.siteState().hosts
        for name in ("dtn1", "dtn4"):
            node.defineNodeInformation({**hosts[name], "hostname": name})
        services = {str(svc) for svc in node.newGraph.subjects(RDF.type, fixtures.NML.Service)}
        self.assertEqual(services, {f"{fixtures.PREFIX}:dtn1:service+hostqos"})
        self.assertEqual(set(node.hosts), {"dtn1", "dtn4"})


class QoSMetricsTest(unittest.TestCase):
    """SNMPMonitoring QoS gauges of host QoS classes."""

    def test_missing_service_values_skipped(self):
        """A class without priority, granularity or availableCapacity still exports its rates."""
        out = fixtures.hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000)
        prom = SNMPMON["PromOut"].__new__(SNMPMON["PromOut"])
        prom.activeAPI = fixtures.ActiveWrapper()
        registry = CollectorRegistry()
        with mock.patch.dict(SNMPMON, {"getActiveDeltas": mock.Mock(return_value={"output": out})}):
            prom._PromOut__getActiveQoSStates(registry)
        text = generate_latest(registry).decode()
        self.assertRegex(text, 'valuetype="reservableCapacity"[^}]*} 30000.0')
        self.assertNotIn('valuetype="priority"', text)


if __name__ == "__main__":
    unittest.main()
