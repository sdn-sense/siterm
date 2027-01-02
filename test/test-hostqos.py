# pylint: disable=line-too-long,protected-access,too-many-public-methods,too-many-arguments,too-many-positional-arguments
# pylint: disable=too-few-public-methods,ungrouped-imports,attribute-defined-outside-init,consider-using-with,too-many-lines
"""Unit tests for host QoS: models, placement and shares, resolver, delta, REST dispatch, PolicyService parsing and states, ConflictChecker and the model.

Self-contained: in-memory SQLite, fake site state and PolicyService. No SiteFE instance required.

Run:
    cd test
    TZ=UTC python3 -m unittest test-hostqos
"""

import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from pydantic import ValidationError
from rdflib import RDF, Graph, Literal, URIRef
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.ext.compiler import compiles


@compiles(LONGTEXT, "sqlite")
def _longtextSqlite(_type, _compiler, **_kw):
    """Render MySQL LONGTEXT as TEXT on SQLite."""
    return "TEXT"


os.environ["DATABASE_URL"] = "sqlite://"

# pylint: disable=wrong-import-position
from SiteFE.Intents.delta import MRS, NML, buildHostQoSDelta
from SiteFE.Intents.hostqos import hostShares, resolveHostQoS  # skipcq: FLK-E402
from SiteFE.Intents.models import (  # skipcq: FLK-E402
    HostQoSIntent,
    Intent,
    IntentError,
    intentSchema,
    parseIntent,
)
from SiteFE.Intents.network import (  # skipcq: FLK-E402
    NO_END,
    SiteState,
    activeClasses,
    capacity,
    classShares,
    hostsState,
    placePrefix,
    qosHosts,
    usedBandwidth,
    withoutConnection,
)
from SiteFE.Intents.resolver import _Facts  # skipcq: FLK-E402
from SiteFE.PolicyService.stateMachine import StateMachine  # skipcq: FLK-E402
from SiteRMLibs.CustomExceptions import OverlapException  # skipcq: FLK-E402
from SiteRMLibs.DBBackend import dbinterface  # skipcq: FLK-E402
from SiteRMLibs.DBModels import REGISTRY, Base  # skipcq: FLK-E402

SITE = "T0_TEST"
NOW = 1798000000
PREFIX = "urn:ogf:network:example.org:2026"
ALWAYS = {"existsDuring": {"start": 0, "end": NO_END}}

with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write(f"SITENAME: {SITE}\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
        mock.patch("SiteFE.PolicyService.stateMachine.StateMachine"),
        mock.patch("SiteRMLibs.Auth.AuthHandler"),
    ):
        from SiteFE.LookUpService.modules.deltainfo import DeltaInfo
        from SiteFE.LookUpService.modules.nodeinfo import NodeInfo
        from SiteFE.LookUpService.modules.rdfhelper import RDFHelper
        from SiteFE.PolicyService.deltachecks import ConflictChecker
        from SiteFE.PolicyService.policyService import PolicyService
        from SiteFE.REST import Frontend as FrontendAPI

        # snmpmon imports easysnmp at module level; ActiveWrapper does not use it.
        _snmp = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"easysnmp": sys.modules.get("easysnmp", _snmp), "easysnmp.exceptions": sys.modules.get("easysnmp.exceptions", _snmp.exceptions)}):
            from SiteFE.SNMPMonitoring.snmpmon import ActiveWrapper
        from SiteFE.REST import Intent as IntentAPI

PREFIXES = {
    "site": PREFIX,
    "nml": "http://schemas.ogf.org/nml/2013/03/base#",
    "mrs": "http://schemas.ogf.org/mrs/2013/12/topology#",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
}


def _host(intfs, noqos=False, updated=NOW, declared=None, l3ranges=None):
    """Hostinfo of a host: intfs {name: (capacity, [addresses])}, declared and l3ranges {device: (master, range or [ranges])}."""
    netinfo = {name: {"10": [{"ipv6-address": addr} for addr in addrs], "bwParams": {"maximumCapacity": cap, "minimumCapacity": 100, "granularity": 100}} for name, (cap, addrs) in intfs.items()}
    hostqos = {dev: {"master_intf": master, "ipv6_range": rng} for dev, (master, rng) in (declared or {}).items()}
    l3 = {dev: {"master_intf": master, "ipv6_range": rng} for dev, (master, rng) in (l3ranges or {}).items()}
    return {"updatedate": updated, "hostinfo": {"NetInfo": {"interfaces": netinfo}, "Summary": {"config": {"agent": {"noqos": noqos}, "qos": {"interfaces": l3, "hostqos_interfaces": hostqos}}}}}


def siteState(active=None):
    """Five hosts: dtn1 100G and dtn2 40G declare namespace range 2001:db8:20:1::/64 and one /128 each of 2001:db8:80::/64 (one pod per host);
    dtn3 declares 2001:db8:30::/64 on two NICs; dtn4 noqos; dtn5 stale. dtn1 also has an undeclared NIC address (2001:db8:70::10) and a SENSE L3 range.
    """
    hosts = {
        "dtn1": _host(
            {"enp1": (100000, ["2001:db8:10:1::10/64", "2001:db8:70::10/64", "fe80::1/64"])},
            declared={"enp1": ("enp1", "2001:db8:10:1::/64"), "ns-atlas": ("enp1", "2001:db8:20:1::/64"), "xrd1": ("enp1", ["2001:db8:80::1:1/128"])},
            l3ranges={"sense-l3": ("enp1", "2001:db8:60::/64")},
        ),
        "dtn2": _host(
            {"enp1": (40000, ["2001:db8:10:2::10/64"])},
            declared={"enp1": ("enp1", "2001:db8:10:2::/64"), "ns-atlas": ("enp1", "2001:db8:20:1::/64"), "xrd1": ("enp1", ["2001:db8:80::1:2/128"])},
        ),
        "dtn3": _host({"enp1": (100000, []), "enp2": (100000, [])}, declared={"a": ("enp1", "2001:db8:30::/64"), "b": ("enp2", "2001:db8:30::/64")}),
        "dtn4": _host({"enp1": (100000, ["2001:db8:40::10/64"])}, noqos=True, declared={"enp1": ("enp1", "2001:db8:40::/64")}),
        "dtn5": _host({"enp1": (100000, ["2001:db8:50::10/64"])}, updated=NOW - 1000, declared={"enp1": ("enp1", "2001:db8:50::/64")}),
    }
    main = {SITE: {"domain": "example.org", "year": 2026, "switch": []}}
    return SiteState(SITE, main, {}, hosts, {}, active or {}, NOW)


def qosIntent(classes, host=None, **extra):
    """Host QoS request body."""
    return {"kind": "hostqos", "host": host, "classes": classes, **extra}


def qclass(name, prefixes, commit, mx=None, unit="mbps"):
    """One class body."""
    return {"name": name, "prefixes": prefixes, "commit": commit, "unit": unit, **({"max": mx} if mx is not None else {})}


def resolve(state, body):
    """Validate and resolve a request body."""
    return resolveHostQoS(state, HostQoSIntent.model_validate(body).toResolverDict(state.now))


def vlanConn(host="dtn1", port="enp1", mbps=60000, ip="2001:db8:10:1::99/64"):
    """Active vsw entry with a bandwidth reservation and an assigned address on a host port."""
    data = {"hasService": {"type": "guaranteedCapped", "reservableCapacity": mbps, "unit": "mbps"}, "hasNetworkAddress": {"ipv6-address": {"value": ip}}}
    return {"vsw": {"urn:conn1": {"_params": ALWAYS, host: {port: data}}}}


def hostqosEntry(prefixes, commit, mx, scope="site", uid="old"):
    """Active hostqos entry as PolicyService stores it."""
    svc = f"{PREFIX}:service+hostqos" if scope == "site" else f"{PREFIX}:{scope}:service+hostqos"
    uri = f"{svc}:conn+local+{uid}:qos+a"
    item = {
        "uri": uri,
        "name": "a",
        "hasService": {"uri": uri, "type": "softCapped", "reservableCapacity": commit, "maximumCapacity": mx, "unit": "mbps"},
        "hasNetworkAddress": {"ipv6-prefix-list": {"uri": f"{uri}:ipv6-prefix-list", "value": prefixes}},
        "_params": copy.deepcopy(ALWAYS),
    }
    return {"hostqos": {uri: {"_params": copy.deepcopy(ALWAYS), scope: {"qos": item}}}}


class ModelTest(unittest.TestCase):
    """Request models."""

    def test_kind_dispatch(self):
        """No kind is a path intent; kind hostqos picks the host QoS model."""
        self.assertIsInstance(parseIntent({"connections": [{"name": "c", "terminals": [{"node": "a", "port": "p"}, {"node": "b", "port": "q"}]}]}), Intent)
        self.assertIsInstance(parseIntent(qosIntent([qclass("a", ["2001:db8::/64"], 1000)])), HostQoSIntent)

    def test_prefix_lengths(self):
        """Any IPv6 length up to /128 is accepted; a non-strict network is rejected."""
        HostQoSIntent.model_validate(qosIntent([qclass("a", ["2001:db8::1/128", "10.0.0.0/24"], 1000)]))
        with self.assertRaises(ValidationError):
            HostQoSIntent.model_validate(qosIntent([qclass("a", ["2001:db8::1/64"], 1000)]))

    def test_rejects(self):
        """Overlapping prefixes, duplicate names, max below commit, URI-unsafe names and unknown fields."""
        bad = [
            qosIntent([qclass("a", ["2001:db8::/48"], 1000), qclass("b", ["2001:db8:0:1::/64"], 1000)]),
            qosIntent([qclass("a", ["2001:db8::/64"], 1000), qclass("a", ["2001:db8:1::/64"], 1000)]),
            qosIntent([qclass("a", ["2001:db8::/64"], 1000, 500)]),
            qosIntent([qclass("a:b", ["2001:db8::/64"], 1000)]),
            qosIntent([qclass("a", ["2001:db8::/64"], 1000)], port="enp1"),
            qosIntent([qclass("a", ["2001:db8::/64"], 0)]),
        ]
        for body in bad:
            with self.subTest(body=body), self.assertRaises(ValidationError):
                HostQoSIntent.model_validate(body)

    def test_resolver_dict(self):
        """Units become Mbit/s, max defaults to commit, no schedule means now..NO_END."""
        out = HostQoSIntent.model_validate(qosIntent([qclass("a", ["2001:db8::/64"], 2, unit="gbps")], host="dtn1")).toResolverDict(NOW)
        self.assertEqual(out["classes"], [{"name": "a", "prefixes": ["2001:db8::/64"], "commit_mbps": 2000, "max_mbps": 2000}])
        self.assertEqual(out["schedule"], {"start": NOW, "end": NO_END})
        self.assertEqual(out["host"], "dtn1")

    def test_rate_upper_bound(self):
        """Commit and max are limited to 10 Tbit/s after the unit conversion."""
        HostQoSIntent.model_validate(qosIntent([qclass("a", ["2001:db8::/64"], 10000, 10000, "gbps")]))
        for body in (qclass("a", ["2001:db8::/64"], 1, 10**17, "gbps"), qclass("a", ["2001:db8::/64"], 10001, unit="gbps"), qclass("a", ["2001:db8::/64"], 1, 10000001)):
            with self.subTest(body=body), self.assertRaises(ValidationError) as ctx:
                HostQoSIntent.model_validate(qosIntent([body]))
            self.assertIn("10000000 mbps", str(ctx.exception))

    def test_schema(self):
        """Top level stays the path schema; the host QoS schema is a closed object in $defs."""
        schema = intentSchema()
        self.assertIn("connections", schema["properties"])
        self.assertIs(schema["$defs"]["HostQoSIntent"]["additionalProperties"], False)
        self.assertIs(schema["$defs"]["HostQoSClass"]["additionalProperties"], False)


class HostSharesTest(unittest.TestCase):
    """hostShares: what /frontend/hostqos returns to an Agent."""

    def test_shares(self):
        """Started site class: each host gets its own share and last reported state; a host-scope class only on its host; a future class is left out."""
        site = hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000)
        uri = next(iter(site["hostqos"]))
        site["hostqos"][uri]["site"]["qos"]["_params"]["hoststates"] = {"dtn1": {"enp1": "activated"}}
        other = hostqosEntry(["2001:db8:10:2::/64"], 1000, 1000, scope="dtn2", uid="h2")
        future = hostqosEntry(["2001:db8:10:1::/64"], 1000, 1000, uid="f1")
        next(iter(future["hostqos"].values()))["site"]["qos"]["_params"]["existsDuring"]["start"] = NOW + 3600
        state = siteState({"hostqos": {**site["hostqos"], **other["hostqos"], **future["hostqos"]}})
        nic = siteState(hostqosEntry(["2001:db8:10:1::/64"], 1000, 1000, uid="n1"))
        self.assertEqual([(item["intf"], item["device"]) for item in hostShares(nic, "dtn1")], [("enp1", "enp1")])
        self.assertEqual(
            hostShares(state, "dtn1"), [{"uri": uri, "name": "a", "intf": "enp1", "device": "ns-atlas", "commit": 21400, "max": 42800, "prefixes": ["2001:db8:20:1::/64"], "state": "activated"}]
        )
        self.assertEqual([(item["commit"], item["state"]) for item in hostShares(state, "dtn2")], [(8500, ""), (1000, "")])
        self.assertEqual(hostShares(state, "dtn9"), [])

    def test_shares_split_by_device(self):
        """One class leaving through two devices of one NIC gives each device half of the NIC share."""
        state = siteState(hostqosEntry(["2001:db8:20::/48"], 1000, 2000, scope="dtn1"))
        state.hosts["dtn1"]["hostinfo"]["Summary"]["config"]["qos"]["hostqos_interfaces"]["d2"] = {"master_intf": "enp1", "ipv6_range": "2001:db8:20:2::/64"}
        self.assertEqual(
            [(s["intf"], s["device"], s["commit"], s["max"], s["prefixes"]) for s in hostShares(state, "dtn1")],
            [("enp1", "d2", 500, 1000, ["2001:db8:20:2::/64"]), ("enp1", "ns-atlas", 500, 1000, ["2001:db8:20:1::/64"])],
        )

    def test_shares_minimum_zero(self):
        """An Agent reporting minimumCapacity 0 still gets a commit of at least 1 Mbit/s per NIC and per device."""
        state = siteState(hostqosEntry(["2001:db8:20::/48"], 1, 1, scope="dtn1"))
        state.hosts["dtn1"]["hostinfo"]["NetInfo"]["interfaces"]["enp1"]["bwParams"]["minimumCapacity"] = 0
        state.hosts["dtn1"]["hostinfo"]["Summary"]["config"]["qos"]["hostqos_interfaces"]["d2"] = {"master_intf": "enp1", "ipv6_range": "2001:db8:20:2::/64"}
        self.assertEqual(classShares(state, {"prefixes": ["2001:db8:10:1::/64"], "commit_mbps": 50, "max_mbps": 80}, "dtn1")[("dtn1", "enp1")]["commit"], 1)
        self.assertEqual([(s["device"], s["commit"], s["max"]) for s in hostShares(state, "dtn1")], [("d2", 1, 1), ("ns-atlas", 1, 1)])


class HostQoSEndpointTest(unittest.TestCase):
    """GET /frontend/hostqos reads hosts, hostinfo files and the newest activeDeltas row."""

    def test_endpoint(self):
        """The Agent of dtn1 gets its share of an active site class; a host with an unreadable hostinfo file is skipped."""
        dbI = dbinterface()
        Base.metadata.create_all(dbI.db.engine, tables=[REGISTRY[name].__table__ for name in ("hosts", "activeDeltas")])
        with tempfile.TemporaryDirectory() as tmp:
            for idx, (name, host) in enumerate(siteState().hosts.items()):
                path = os.path.join(tmp, f"{name}.json")
                with open(path, "w", encoding="utf-8") as fd:
                    json.dump(host["hostinfo"], fd)
                dbI.insert("hosts", [{"ip": f"10.0.0.{idx}", "hostname": name, "insertdate": NOW, "updatedate": host["updatedate"], "hostinfo": path}])
            dbI.insert("hosts", [{"ip": "10.0.0.99", "hostname": "broken", "insertdate": NOW, "updatedate": NOW, "hostinfo": os.path.join(tmp, "missing.json")}])
            dbI.insert("activeDeltas", [{"insertdate": 1, "updatedate": 1, "output": json.dumps(hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000))}])
            deps = {"dbI": dbI, "config": {"MAIN": {SITE: {}}}, "user": {"user_info": {"sub": "agent", "perm": READ}}}
            with mock.patch.object(FrontendAPI, "getUTCnow", return_value=NOW):
                resp = asyncio.run(FrontendAPI.gethostqos(request=FakeRequest(), sitename=SITE, hostname="dtn1", deps=deps, _forbid=None))
        self.assertEqual([(item["intf"], item["commit"], item["max"]) for item in json.loads(resp.body)], [("enp1", 21400, 42800)])

    def test_qosdata_subtracts_hostqos(self):
        """/frontend/qosdata sums each NIC minus its host QoS commits: (100G - 21.4G) + (40G - 8.5G)."""
        dbI = dbinterface()
        Base.metadata.create_all(dbI.db.engine, tables=[REGISTRY[name].__table__ for name in ("hosts", "activeDeltas")])
        with tempfile.TemporaryDirectory() as tmp:
            for idx, (name, host) in enumerate(siteState().hosts.items()):
                # qosdata is the SENSE L3 budget: the namespace ranges are SENSE ranges here, not Host QoS ones.
                qos = host["hostinfo"]["Summary"]["config"]["qos"]
                qos["interfaces"].update({dev: qos["hostqos_interfaces"].pop(dev) for dev in ("ns-atlas", "a", "b") if dev in qos["hostqos_interfaces"]})
                path = os.path.join(tmp, f"{name}.json")
                with open(path, "w", encoding="utf-8") as fd:
                    json.dump(host["hostinfo"], fd)
                dbI.insert("hosts", [{"ip": f"10.0.0.{idx}", "hostname": name, "insertdate": NOW, "updatedate": host["updatedate"], "hostinfo": path}])
            dbI.insert("activeDeltas", [{"insertdate": 1, "updatedate": 1, "output": json.dumps(hostqosEntry(["2001:db8:10::/48"], 30000, 60000))}])
            deps = {"dbI": dbI, "config": {"MAIN": {SITE: {}}}, "user": {"user_info": {"sub": "agent", "perm": READ}}}
            with mock.patch.object(FrontendAPI, "getUTCnow", return_value=NOW):
                resp = asyncio.run(FrontendAPI.getqosdata(request=FakeRequest(), sitename=SITE, limit=100, deps=deps, _forbid=None))
        out = json.loads(resp.body)[0]
        self.assertEqual(out["2001:db8:20:1::/64"], 78600 + 31500)
        self.assertEqual(out["2001:db8:30::/64"], 200000)


class QoSStatsTest(unittest.TestCase):
    """PUT and GET /frontend/qosstats: latest counters per host, kept as a file next to hostinfo."""

    def setUp(self):
        """Create a hosts table with dtn1 and dtn2 whose hostinfo files live in a temp directory."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dbI = dbinterface()
        Base.metadata.create_all(self.dbI.db.engine, tables=[REGISTRY["hosts"].__table__])
        for idx, name in enumerate(("dtn1", "dtn2")):
            self.dbI.insert("hosts", [{"ip": f"10.0.0.{idx}", "hostname": name, "insertdate": NOW, "updatedate": NOW, "hostinfo": os.path.join(self.tmp.name, name, "hostinfo.json")}])
        self.deps = {"dbI": self.dbI, "config": {"MAIN": {SITE: {}}}, "user": {"user_info": {"sub": "agent", "perm": WRITE}}}

    @staticmethod
    def upload(bytesSent=100, uri=None):
        """One counter upload."""
        cls = {"interface": "enp1-output", "device": "enp1", "direction": "output", "name": "hq0", "classid": "1:11", "uri": uri, "commit_mbit": 32000, "max_mbit": 100000, "bytes": bytesSent}
        return FrontendAPI.QoSStats.model_validate({"time": NOW, "classes": [cls]})

    def put(self, hostname, item):
        """PUT /frontend/qosstats/<hostname>."""
        with mock.patch.object(FrontendAPI, "getUTCnow", return_value=NOW + 1):
            return asyncio.run(FrontendAPI.putqosstats(request=FakeRequest(), item=item, sitename=SITE, hostname=hostname, deps=self.deps, _forbid=None))

    def get(self, **query):
        """GET /frontend/qosstats."""
        query.setdefault("hostname", None)
        query.setdefault("format", "json")
        return asyncio.run(FrontendAPI.getqosstats(request=FakeRequest(), sitename=SITE, deps=self.deps, _forbid=None, **query))

    def test_latest_only_next_to_hostinfo(self):
        """A second upload replaces the first; the file sits beside hostinfo.json."""
        self.put("dtn1", self.upload(100))
        self.put("dtn1", self.upload(250))
        with open(os.path.join(self.tmp.name, "dtn1", "qosstats.json"), encoding="utf-8") as fd:
            stored = json.load(fd)
        self.assertEqual((stored["hostname"], stored["received"], stored["classes"][0]["bytes"]), ("dtn1", NOW + 1, 250))

    def test_unknown_host(self):
        """Counters for a host the Frontend does not know are refused; nothing is written."""
        with self.assertRaises(HTTPException) as ctx:
            self.put("../../etc", self.upload())
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_bad_payload(self):
        """Unknown fields, shell text in names and negative counters are rejected by the model."""
        good = self.upload().model_dump()
        for change in ({"name": "hq0;reboot"}, {"uri": "urn:x y"}, {"bytes": -1}, {"extra": 1}, {"direction": "both"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                FrontendAPI.QoSStats.model_validate({"time": NOW, "classes": [{**good["classes"][0], **change}]})

    def test_get_json_and_filter(self):
        """All hosts with an upload, or one host; hosts without an upload are left out."""
        self.put("dtn1", self.upload(100))
        self.assertEqual([doc["hostname"] for doc in json.loads(self.get().body)], ["dtn1"])
        self.assertEqual(json.loads(self.get(hostname="dtn2").body), [])
        self.assertEqual(json.loads(self.get(hostname="dtn1").body)[0]["classes"][0]["bytes"], 100)

    def test_get_prometheus(self):
        """Prometheus text: one counter per statistic with class labels, commit and max gauges, the read time per host."""
        self.put("dtn1", self.upload(100, uri="urn:ogf:network:x:service+hostqos:conn+local+u1:qos+atlas"))
        resp = self.get(format="prometheus")
        text = resp.body.decode()
        self.assertTrue(resp.media_type.startswith("text/plain"))
        labels = 'hostname="dtn1",interface="enp1-output",device="enp1",direction="output",class="hq0",classid="1:11",uri="urn:ogf:network:x:service+hostqos:conn+local+u1:qos+atlas"'
        self.assertIn(f"siterm_qos_class_bytes_total{{{labels}}} 100\n", text)
        self.assertIn(f"siterm_qos_class_commit_mbit{{{labels}}} 32000\n", text)
        self.assertIn("# TYPE siterm_qos_class_drops_total counter\n", text)
        self.assertIn(f'siterm_qos_stats_time_seconds{{hostname="dtn1"}} {NOW}\n', text)
        self.assertEqual(FrontendAPI._promValue('a"b\\c\nd'), 'a\\"b\\\\c\\nd')


class NodeWriter(NodeInfo, RDFHelper):
    """LookUpService host part without __init__."""


class CapacityTest(unittest.TestCase):
    """Host QoS commits count wherever NIC bandwidth is accounted."""

    def setUp(self):
        """Site state with a host QoS reservation and a VLAN connection."""
        self.state = siteState({**hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000), **vlanConn(mbps=10000, ip="2001:db8:99::1/64")})

    def test_used_bandwidth(self):
        """usedBandwidth adds each NIC's host QoS share to its VLAN reservations."""
        self.assertEqual(usedBandwidth(self.state, "dtn1", "enp1", NOW, NO_END), 10000 + 21400)
        self.assertEqual(usedBandwidth(self.state, "dtn2", "enp1", NOW, NO_END), 8500)

    def test_path_builder_available(self):
        """A VLAN path through dtn1 enp1 only sees what VLANs and host QoS leave."""
        self.assertEqual(_Facts(self.state, NOW, NO_END).port("dtn1", "enp1")["available"], 100000 - 31400)

    def test_without_connection(self):
        """withoutConnection drops the intent's own host QoS classes from the accounting."""
        self.assertEqual(usedBandwidth(withoutConnection(self.state, "old"), "dtn1", "enp1", NOW, NO_END), 10000)

    def test_model_port_capacity(self):
        """LookUpService lowers the host port's reservable and available capacity by its host QoS share."""
        node = NodeWriter.__new__(NodeWriter)  # skipcq: PYL-E1120
        node.prefixes, node.newGraph, node._addedTriples, node.logger, node.sitename = dict(PREFIXES), Graph(), set(), mock.Mock(), SITE
        node.switch = SimpleNamespace(getSystemValidPortName=lambda port: port)
        node.hostQoSShares = {("dtn1", "enp1"): 21400}
        bw = {"maximumCapacity": 99000, "reservableCapacity": 99000, "availableCapacity": 99000, "unit": "mbit", "type": "guaranteedCapped", "granularity": 100}
        node.addAgentConfigtoMRML({"bwParams": dict(bw), "isAlias": "urn:ogf:network:x:sw1:p1"}, ":dtn1:enp1", "dtn1", "enp1")
        node.addAgentConfigtoMRML({"bwParams": dict(bw), "isAlias": "urn:ogf:network:x:sw1:p2"}, ":dtn2:enp1", "dtn2", "enp1")
        values = {
            port: [int(node.newGraph.value(URIRef(f"{PREFIX}:{port}:service+bw"), MRS[key])) for key in ("maximumCapacity", "reservableCapacity", "availableCapacity")]
            for port in ("dtn1:enp1", "dtn2:enp1")
        }
        self.assertEqual(values, {"dtn1:enp1": [99000, 77600, 77600], "dtn2:enp1": [99000, 99000, 99000]})


class DeclaredRangeTest(unittest.TestCase):
    """Only qos.hostqos_interfaces ranges allow a booking; each host shapes the overlap of the booked and its declared range."""

    def setUp(self):
        """Fresh site state."""
        self.state = siteState()

    def test_undeclared_ranges_not_found(self):
        """A NIC address alone and a SENSE L3 (qos.interfaces) range alone do not allow a booking."""
        for prefix in ("2001:db8:70::/64", "2001:db8:60::/64"):
            with self.subTest(prefix=prefix), self.assertRaises(IntentError) as ctx:
                resolve(self.state, qosIntent([qclass("a", [prefix], 1000)]))
            self.assertEqual(ctx.exception.slug, "range-not-found")

    def test_site_scope_over_host_addresses(self):
        """A /64 with one declared /128 per host lands on both hosts; the preview and each Agent get only that host's /128."""
        doc = resolve(self.state, qosIntent([qclass("vo", ["2001:db8:80::/64"], 14000, 28000)]))
        placement = {p["node"]: (p["prefixes"], p["commit"]) for p in doc["classes"][0]["placement"]}
        self.assertEqual(placement, {"dtn1": (["2001:db8:80::1:1/128"], 10000), "dtn2": (["2001:db8:80::1:2/128"], 4000)})
        active = siteState(hostqosEntry(["2001:db8:80::/64"], 14000, 28000))
        self.assertEqual([(s["device"], s["prefixes"]) for s in hostShares(active, "dtn1")], [("xrd1", ["2001:db8:80::1:1/128"])])
        self.assertEqual([(s["device"], s["prefixes"]) for s in hostShares(active, "dtn2")], [("xrd1", ["2001:db8:80::1:2/128"])])

    def test_host_scope_one_address(self):
        """A host-scope /128 lands only on the host that declares it; another host's address is not found there."""
        doc = resolve(self.state, qosIntent([qclass("o1", ["2001:db8:80::1:1/128"], 1000)], host="dtn1"))
        self.assertEqual([(p["node"], p["prefixes"]) for p in doc["classes"][0]["placement"]], [("dtn1", ["2001:db8:80::1:1/128"])])
        with self.assertRaises(IntentError) as ctx:
            resolve(self.state, qosIntent([qclass("o2", ["2001:db8:80::1:2/128"], 1000)], host="dtn1"))
        self.assertEqual(ctx.exception.slug, "range-not-found")

    def test_wider_booking_shapes_declared_range_only(self):
        """A /48 booking over a declared /64 shapes the /64, not the /48."""
        active = siteState(hostqosEntry(["2001:db8:10::/48"], 1000, 1000, scope="dtn1"))
        self.assertEqual([s["prefixes"] for s in hostShares(active, "dtn1")], [["2001:db8:10:1::/64"]])

    def test_sense_range_never_hostqos(self):
        """A hostqos_interfaces entry inside a SENSE qos.interfaces range is ignored, so the range cannot be booked."""
        qos = self.state.hosts["dtn1"]["hostinfo"]["Summary"]["config"]["qos"]["hostqos_interfaces"]
        qos["origin"] = {"master_intf": "enp1", "ipv6_range": ["2001:db8:60::1:1/128"]}
        with self.assertRaises(IntentError) as ctx:
            resolve(self.state, qosIntent([qclass("o", ["2001:db8:60::1:1/128"], 1000)], host="dtn1"))
        self.assertEqual(ctx.exception.slug, "range-not-found")

    def test_bad_config_entry_ignored(self):
        """An invalid range (the 22605: typo) or a missing master_intf in the config is skipped."""
        qos = self.state.hosts["dtn3"]["hostinfo"]["Summary"]["config"]["qos"]["hostqos_interfaces"]
        qos["c"] = {"master_intf": "enp1", "ipv6_range": "22605:d9c0:6:2650::0/64"}
        qos["d"] = {"ipv6_range": "2001:db8:90::/64"}
        self.assertEqual(placePrefix(self.state, ["dtn3"], "2001:db8:90::/64"), [])
        self.assertEqual(placePrefix(self.state, ["dtn3"], "2001:db8:30::/64"), [("dtn3", "enp1"), ("dtn3", "enp2")])


class PlacementTest(unittest.TestCase):
    """Which NICs carry a prefix and how a class is split."""

    def setUp(self):
        """Fresh site state."""
        self.state = siteState()

    def test_hosts(self):
        """Only live hosts with QoS enabled take part."""
        self.assertEqual(qosHosts(self.state), ["dtn1", "dtn2", "dtn3"])
        self.assertEqual(qosHosts(self.state, "dtn4"), [])

    def test_place(self):
        """Declared NIC range, namespace range, two NICs of one host, covering /48, noqos and stale hosts."""
        hosts = qosHosts(self.state)
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:10:1::/64"), [("dtn1", "enp1")])
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:20:1::/64"), [("dtn1", "enp1"), ("dtn2", "enp1")])
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:30::/64"), [("dtn3", "enp1"), ("dtn3", "enp2")])
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:10::/48"), [("dtn1", "enp1"), ("dtn2", "enp1")])
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:40::/64"), [])
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:50::/64"), [])
        self.assertEqual(placePrefix(self.state, hosts, "2001:db8:10:1::10/128"), [("dtn1", "enp1")])

    def test_shares_by_capacity(self):
        """Commit and max split by NIC capacity (100G and 40G), max capped at the NIC."""
        cls = {"prefixes": ["2001:db8:20:1::/64"], "commit_mbps": 70000, "max_mbps": 140000}
        out = classShares(self.state, cls, None)
        self.assertEqual(out[("dtn1", "enp1")], {"commit": 50000, "max": 100000, "prefixes": ["2001:db8:20:1::/64"]})
        self.assertEqual(out[("dtn2", "enp1")], {"commit": 20000, "max": 40000, "prefixes": ["2001:db8:20:1::/64"]})

    def test_shares_host_scope(self):
        """Host scope keeps the whole class on that host."""
        cls = {"prefixes": ["2001:db8:20:1::/64"], "commit_mbps": 30000, "max_mbps": 60000}
        self.assertEqual(classShares(self.state, cls, "dtn2"), {("dtn2", "enp1"): {"commit": 30000, "max": 40000, "prefixes": ["2001:db8:20:1::/64"]}})

    def test_shares_minimum(self):
        """A share never drops below the NIC minimum and is rounded to its granularity."""
        cls = {"prefixes": ["2001:db8:20:1::/64"], "commit_mbps": 150, "max_mbps": 150}
        out = classShares(self.state, cls, None)
        self.assertEqual(out[("dtn2", "enp1")]["commit"], 100)
        self.assertEqual(out[("dtn1", "enp1")]["commit"], 100)

    def test_shares_invariants(self):
        """Every share has 0 < commit <= max <= NIC capacity, for small, uneven and large classes in both scopes, with NIC minimum 100 and 0."""
        for minimum in (100, 0):
            for host in self.state.hosts.values():
                for intf in host["hostinfo"]["NetInfo"]["interfaces"].values():
                    intf["bwParams"]["minimumCapacity"] = minimum
            for prefix, scope in (("2001:db8:20:1::/64", None), ("2001:db8:20:1::/64", "dtn2"), ("2001:db8:30::/64", None), ("2001:db8:10:1::/64", "dtn1")):
                for commit, mx in ((1, 1), (50, 50), (150, 170), (999, 1001), (30000, 60000)):
                    for (host, intf), share in classShares(self.state, {"prefixes": [prefix], "commit_mbps": commit, "max_mbps": mx}, scope).items():
                        with self.subTest(minimum=minimum, prefix=prefix, scope=scope, commit=commit, mx=mx, nic=(host, intf)):
                            self.assertTrue(0 < share["commit"] <= share["max"] <= capacity(self.state, host, intf), share)

    def test_ipv4_declared_address(self):
        """An IPv4 /32 declared next to an IPv6 /128 is placed and handed to the Agent; one inside a SENSE IPv4 range is not."""
        qos = self.state.hosts["dtn1"]["hostinfo"]["Summary"]["config"]["qos"]
        qos["hostqos_interfaces"]["xrd4"] = {"master_intf": "enp1", "ipv4_range": ["192.0.2.10/32"], "ipv6_range": "2001:db8:81::1/128"}
        qos["interfaces"]["sense-l3"]["ipv4_range"] = "198.51.100.0/24"
        qos["hostqos_interfaces"]["bad4"] = {"master_intf": "enp1", "ipv4_range": "198.51.100.7/32"}
        doc = resolve(self.state, qosIntent([qclass("v", ["192.0.2.0/24", "2001:db8:81::/64"], 1000)]))
        self.assertEqual([(p["node"], p["prefixes"]) for p in doc["classes"][0]["placement"]], [("dtn1", ["192.0.2.10/32", "2001:db8:81::1/128"])])
        with self.assertRaises(IntentError) as ctx:
            resolve(self.state, qosIntent([qclass("s", ["198.51.100.7/32"], 1000)]))
        self.assertEqual(ctx.exception.slug, "range-not-found")


class ResolverTest(unittest.TestCase):
    """resolveHostQoS checks and document."""

    def assertProblem(self, state, body, status, slug, pointer=None):
        """Resolve and check the IntentError."""
        with self.assertRaises(IntentError) as ctx:
            resolve(state, body)
        self.assertEqual((ctx.exception.status, ctx.exception.slug), (status, slug), ctx.exception.detail)
        if pointer:
            self.assertEqual(ctx.exception.errors[0]["pointer"], pointer)
        return ctx.exception

    def test_document(self):
        """Site scope: placement per NIC, _internal keeps the request classes."""
        doc = resolve(siteState(), qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 70, 140, "gbps")]))
        self.assertEqual(doc["kind"], "hostqos")
        self.assertIsNone(doc["host"])
        self.assertEqual([(p["node"], p["port"], p["commit"]) for p in doc["classes"][0]["placement"]], [("dtn1", "enp1", 50000), ("dtn2", "enp1", 20000)])
        self.assertEqual(doc["_internal"]["classes"][0]["commit_mbps"], 70000)
        self.assertEqual((doc["_internal"]["start"], doc["_internal"]["end"]), (NOW, NO_END))

    def test_host_errors(self):
        """Unknown, noqos and stale hosts."""
        cls = [qclass("a", ["2001:db8:10:1::/64"], 1000)]
        self.assertProblem(siteState(), qosIntent(cls, host="nope"), 422, "unknown-host", "/host")
        self.assertProblem(siteState(), qosIntent(cls, host="dtn4"), 422, "qos-disabled", "/host")
        self.assertProblem(siteState(), qosIntent(cls, host="dtn5"), 422, "host-unavailable", "/host")

    def test_range_not_found(self):
        """A prefix no live QoS host carries, or carried only by another host than the scope."""
        self.assertProblem(siteState(), qosIntent([qclass("a", ["2001:db8:99::/64"], 1000)]), 422, "range-not-found", "/classes/0/prefixes/0")
        self.assertProblem(siteState(), qosIntent([qclass("a", ["2001:db8:10:1::/64", "2001:db8:10:2::/64"], 1000)], host="dtn1"), 422, "range-not-found", "/classes/0/prefixes/1")

    def test_vlan_bandwidth(self):
        """VLAN reservations on the NIC count against the class."""
        state = siteState({**vlanConn(ip="2001:db8:99::1/64")})
        err = self.assertProblem(state, qosIntent([qclass("a", ["2001:db8:20:1::/64"], 50000)], host="dtn1"), 409, "insufficient-bandwidth", "/classes")
        self.assertEqual(err.extra["bottleneck"], {"node": "dtn1", "port": "enp1", "available": 40000})
        resolve(state, qosIntent([qclass("a", ["2001:db8:20:1::/64"], 40000)], host="dtn1"))

    def test_hostqos_bandwidth(self):
        """Shares of active site classes count on each NIC: 30G over 100G+40G puts 21.4G on dtn1."""
        state = siteState(hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000))
        self.assertProblem(state, qosIntent([qclass("b", ["2001:db8:10:1::/64"], 80000)], host="dtn1"), 409, "insufficient-bandwidth")
        resolve(state, qosIntent([qclass("b", ["2001:db8:10:1::/64"], 78000)], host="dtn1"))

    def test_prefix_in_use(self):
        """Overlap with an active class in an overlapping scope; withoutConnection drops the intent's own classes; other host scope does not overlap."""
        body = qosIntent([qclass("b", ["2001:db8:20:1::/80"], 1000)], host="dtn1")
        self.assertProblem(siteState(hostqosEntry(["2001:db8:20:1::/64"], 1000, 1000)), body, 409, "prefix-in-use", "/classes/0/prefixes/0")
        resolve(withoutConnection(siteState(hostqosEntry(["2001:db8:20:1::/64"], 1000, 1000)), "old"), body)
        resolve(siteState(hostqosEntry(["2001:db8:20:1::/64"], 1000, 1000, scope="dtn2")), body)

    def test_expired_class_ignored(self):
        """Active classes outside the window do not count."""
        entry = hostqosEntry(["2001:db8:20:1::/64"], 1000, 1000)
        next(iter(entry["hostqos"].values()))["site"]["qos"]["_params"] = {"existsDuring": {"start": 0, "end": NOW - 10}}
        self.assertEqual(activeClasses(siteState(entry), NOW, NO_END), [])

    def test_address_in_use(self):
        """A prefix containing an address a VLAN connection assigned."""
        self.assertProblem(siteState(vlanConn(mbps=1000)), qosIntent([qclass("a", ["2001:db8:10:1::/64"], 1000)]), 409, "address-in-use", "/classes/0/prefixes/0")

    def test_max_below_nic_minimum(self):
        """A max that the NIC minimum would round above is rejected on /classes/<i>/max; a commit raised to the minimum within max is fine."""
        err = self.assertProblem(siteState(), qosIntent([qclass("a", ["2001:db8:10:1::/64"], 50, 50)], host="dtn1"), 422, "share-below-minimum", "/classes/0/max")
        self.assertIn("dtn1 enp1 100 Mbit/s", err.detail)
        cls = [qclass("ok", ["2001:db8:10:1::/64"], 1000), qclass("b", ["2001:db8:20:1::/64"], 150, 150)]
        self.assertProblem(siteState(), qosIntent(cls), 422, "share-below-minimum", "/classes/1/max")
        doc = resolve(siteState(), qosIntent([qclass("a", ["2001:db8:10:1::/64"], 50, 200)], host="dtn1"))
        self.assertEqual([(p["commit"], p["max"]) for p in doc["classes"][0]["placement"]], [(100, 200)])


class DeltaTest(unittest.TestCase):
    """buildHostQoSDelta triples."""

    @staticmethod
    def graph(body, uid="u1"):
        """Resolve, build and parse the delta."""
        state = siteState()
        ntriples, uris = buildHostQoSDelta(state, resolve(state, body), uid)
        graph = Graph()
        graph.parse(data=ntriples, format="nt")
        return graph, uris

    def test_site_scope(self):
        """One BandwidthService per class under the site service, with prefix lists per family, lifetime and tag."""
        graph, uris = self.graph(qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000), qclass("cms", ["2001:db8:30::/64"], 2000)]))
        svc = URIRef(f"{PREFIX}:service+hostqos")
        self.assertEqual(uris, [f"{PREFIX}:service+hostqos:conn+local+u1:qos+atlas", f"{PREFIX}:service+hostqos:conn+local+u1:qos+cms"])
        atlas, cms = URIRef(uris[0]), URIRef(uris[1])
        self.assertEqual(set(graph.objects(svc, NML.hasService)), {atlas, cms})
        self.assertEqual(graph.value(atlas, MRS.type), Literal("softCapped"))
        self.assertEqual(graph.value(cms, MRS.type), Literal("guaranteedCapped"))
        self.assertEqual(int(graph.value(atlas, MRS.reservableCapacity)), 30000)
        self.assertEqual(int(graph.value(atlas, MRS.maximumCapacity)), 60000)
        self.assertEqual(graph.value(atlas, MRS.tag), Literal("local+u1"))
        addr = URIRef(f"{uris[0]}:ipv6-prefix-list")
        self.assertEqual(graph.value(addr, MRS.value), Literal("2001:db8:20:1::/64"))
        self.assertIsNotNone(graph.value(atlas, NML.existsDuring))
        self.assertIsNone(graph.value(atlas, NML.hasLabel))

    def test_host_scope_mixed_families(self):
        """Host scope uses the host service; IPv4 and IPv6 prefixes go to separate lists."""
        state = siteState()
        state.hosts["dtn1"]["hostinfo"]["Summary"]["config"]["qos"]["hostqos_interfaces"]["enp1"]["ipv4_range"] = "10.1.0.0/24"
        body = qosIntent([qclass("a", ["2001:db8:10:1::/64", "10.1.0.0/24"], 1000)], host="dtn1")
        ntriples, uris = buildHostQoSDelta(state, resolve(state, body), "u2")
        graph = Graph()
        graph.parse(data=ntriples, format="nt")
        self.assertTrue(uris[0].startswith(f"{PREFIX}:dtn1:service+hostqos:conn+local+u2:"))
        self.assertEqual(graph.value(URIRef(f"{uris[0]}:ipv4-prefix-list"), MRS.value), Literal("10.1.0.0/24"))
        self.assertEqual(graph.value(URIRef(f"{uris[0]}:ipv6-prefix-list"), MRS.value), Literal("2001:db8:10:1::/64"))


READ, WRITE, ADMIN = 1, 2, 4
TABLES = ("deltas", "states", "models", "intents", "instancestartend", "deltasusertracking", "servicestates", "activeDeltas")
SCHEDULE = {"start": "2027-01-15T08:10:00Z", "end": "2027-01-16T08:00:00Z"}


class FakeRequest:
    """Minimal Request: headers, base_url and an awaitable body."""

    def __init__(self, obj=None, ctype="application/json"):
        self.headers = {"accept": "application/json", "content-type": ctype}
        self.base_url = "http://fe/"
        self._body = json.dumps(obj).encode()

    async def body(self):
        """Return the raw body."""
        return self._body


class RestTest(unittest.TestCase):
    """POST, GET, DELETE and PATCH of host QoS intents through SiteFE.REST.Intent."""

    def setUp(self):
        """Create the intent tables and stub the site state, readiness, clock and PolicyService."""
        self.dbI = dbinterface()
        Base.metadata.create_all(self.dbI.db.engine, tables=[REGISTRY[name].__table__ for name in TABLES])
        self.dbI.insert("models", [{"uid": "m1", "insertdate": 1, "fileloc": "models/m1"}])
        self.state = siteState()
        self.sent = []
        patches = [
            mock.patch.object(IntentAPI, "loadSiteState", side_effect=lambda _deps, _site: copy.deepcopy(self.state)),
            mock.patch.object(IntentAPI, "checkReadyState", return_value=True),
            mock.patch.object(IntentAPI, "getUTCnow", return_value=NOW),
            mock.patch.object(IntentAPI, "_submitToPolicyService", side_effect=self._policyService),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def _policyService(self, _request, deps, _sitename, item):
        """Accept every delta and store its row."""
        self.sent.append(item)
        delta = {"ID": item.id, "insertdate": NOW, "updatedate": NOW, "Type": "submission", "content": item.model_dump(), "modelId": "m1", "modadd": "idle", "State": "accepted"}
        deps["stateMachine"]._newdelta(deps["dbI"], delta, "accepted")
        return delta

    def deps(self, perm):
        """Fake dependency dict for a user with a permission level."""
        machine = StateMachine.__new__(StateMachine)
        machine.logger = mock.Mock()
        return {"dbI": self.dbI, "config": {"MAIN": {SITE: {}}}, "user": {"user_info": {"sub": "alice", "perm": perm}}, "stateMachine": machine}

    def call(self, handler, perm=ADMIN, **kwargs):
        """Run an endpoint handler directly."""
        return asyncio.run(handler(sitename=SITE, deps=self.deps(perm), _forbid=None, **kwargs))

    def submit(self, obj, perm=ADMIN, dry_run=False):
        """POST /intents."""
        return self.call(IntentAPI.submitIntent, perm, request=FakeRequest(obj), dry_run=dry_run, idempotencyKey=None)

    @staticmethod
    def body():
        """A booked site-scope request with a schedule."""
        return qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000)], schedule=SCHEDULE)

    def setActive(self, output):
        """Store a newer activeDeltas row."""
        stamp = self.dbI.count("activeDeltas") + 1
        self.dbI.insert("activeDeltas", [{"insertdate": stamp, "updatedate": stamp, "output": json.dumps(output)}])

    def test_admin_only(self):
        """Read and write users get 403 for submit and dry run; nothing is sent."""
        for perm in (READ, WRITE):
            for dry in (False, True):
                with self.subTest(perm=perm, dry=dry), self.assertRaises(HTTPException) as ctx:
                    self.submit(self.body(), perm, dry)
                self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self.sent, [])

    def test_dry_run(self):
        """Admin dry run returns the placement without _internal and books nothing."""
        resp = self.submit(self.body(), dry_run=True)
        self.assertEqual(resp.status_code, 200, resp.body)
        doc = json.loads(resp.body)
        self.assertNotIn("_internal", doc)
        self.assertEqual(len(doc["classes"][0]["placement"]), 2)
        self.assertEqual(self.sent, [])

    def test_submit_get_delete(self):
        """Submit sends the addition delta; the record activates once its class is active; delete needs admin and sends the reduction."""
        resp = self.submit(qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000)]))
        self.assertEqual(resp.status_code, 202, resp.body)
        rec = json.loads(resp.body)
        self.assertEqual(rec["state"], "committed")
        self.assertIn(f"{PREFIX}:service+hostqos> <http://schemas.ogf.org/nml/2013/03/base#hasService>", self.sent[0].addition)
        self.assertEqual(rec["connection_ids"], [f"{PREFIX}:service+hostqos:conn+local+{rec['id']}:qos+atlas"])
        self.dbI.update("deltas", [{"id": self.dbI.get("deltas")[0]["id"], "state": "activated"}])
        self.setActive({"hostqos": {}})
        got = json.loads(self.call(IntentAPI.getIntent, request=FakeRequest(), intent_id=rec["id"]).body)
        self.assertEqual((got["state"], got["error"]), ("failed", "connection is not in the active configuration"))
        self.setActive({"hostqos": {rec["connection_ids"][0]: {}}})
        got = json.loads(self.call(IntentAPI.getIntent, request=FakeRequest(), intent_id=rec["id"]).body)
        self.assertEqual(got["state"], "activated")
        with self.assertRaises(HTTPException) as ctx:
            self.call(IntentAPI.deleteIntent, WRITE, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual(ctx.exception.status_code, 403)
        resp = self.call(IntentAPI.deleteIntent, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual(resp.status_code, 202, resp.body)
        self.assertEqual(self.sent[-1].reduction, self.sent[0].addition)

    def test_patch_extends_without_self_conflict(self):
        """Extending the end re-resolves without the intent's own active classes."""
        rec = json.loads(self.submit(self.body()).body)
        own = hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000, uid=rec["id"])
        self.state = siteState(own)
        etag = f'"{rec["id"]}-1"'
        req = FakeRequest({"schedule": {"end": "2027-01-20T00:00:00Z"}}, ctype="application/merge-patch+json")
        resp = self.call(IntentAPI.patchIntent, request=req, intent_id=rec["id"], ifMatch=etag, dry_run=False)
        self.assertEqual(resp.status_code, 200, resp.body)
        self.assertEqual(json.loads(resp.body)["schedule"]["end"], "2027-01-20T00:00:00Z")

    def bookAfter(self, rec, commit):
        """Make the intent's class and a dtn1-only class of another booking that starts when the intent ends active."""
        own = hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000, uid=rec["id"])
        other = hostqosEntry(["2001:db8:10:1::/64"], commit, commit, uid="other")
        for entry in other["hostqos"].values():
            entry["_params"]["existsDuring"]["start"] = entry["site"]["qos"]["_params"]["existsDuring"]["start"] = self.dbI.get("intents")[0]["endtime"]
        own["hostqos"].update(other["hostqos"])
        self.state = siteState(own)

    def test_patch_grown_window_conflict(self):
        """A longer window that runs into another booking's bandwidth gets 409 with the error pointer on /schedule/end and changes nothing."""
        rec = json.loads(self.submit(self.body()).body)
        self.bookAfter(rec, 90000)
        resp = self.patch(rec, {"schedule": {"end": "2027-01-20T00:00:00Z"}})
        self.assertEqual((resp.status_code, self.slug(resp)), (409, "insufficient-bandwidth"), resp.body)
        errors = json.loads(resp.body)["errors"]
        self.assertTrue(errors)
        self.assertEqual({err["pointer"] for err in errors}, {"/schedule/end"})
        row = self.dbI.get("intents")[0]
        self.assertEqual((self.dbI.count("instancestartend"), row["version"], json.loads(row["history"])), (0, 1, []))

    def test_patch_grown_window_all_classes(self):
        """A longer window that fits next to the other booking writes one instancestartend row per class URI."""
        classes = [qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000), qclass("xrd", ["2001:db8:80::/64"], 1000)]
        rec = json.loads(self.submit(qosIntent(classes, schedule=SCHEDULE)).body)
        self.bookAfter(rec, 50000)
        resp = self.patch(rec, {"schedule": {"end": "2027-01-20T00:00:00Z"}})
        self.assertEqual(resp.status_code, 200, resp.body)
        self.assertEqual(json.loads(resp.body)["schedule"]["end"], "2027-01-20T00:00:00Z")
        row = self.dbI.get("intents")[0]
        rows = self.dbI.get("instancestartend")
        self.assertEqual(len(rec["connection_ids"]), 2)
        self.assertEqual(sorted(item["instanceid"] for item in rows), sorted(rec["connection_ids"]))
        self.assertEqual({(item["starttimestamp"], item["endtimestamp"]) for item in rows}, {(row["starttime"], row["endtime"])})

    def booked(self, classes=None):
        """Submit a site request, activate its delta and make its classes active; return the record."""
        rec = json.loads(self.submit(qosIntent(classes or [qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000)])).body)
        self.dbI.update("deltas", [{"id": self.dbI.get("deltas")[0]["id"], "state": "activated"}])
        self.state = siteState(hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000, uid=rec["id"]))
        return rec

    def patch(self, rec, obj, perm=ADMIN, etag=None, dry_run=False):
        """PATCH /intents/{id} with a merge-patch body."""
        req = FakeRequest(obj, ctype="application/merge-patch+json")
        return self.call(IntentAPI.patchIntent, perm, request=req, intent_id=rec["id"], ifMatch=etag or f'"{rec["id"]}-1"', dry_run=dry_run)

    def test_patch_classes_one_delta(self):
        """New classes go out as one delta: reduction is the booked addition, addition keeps the class URI with new rates; a removed class only leaves."""
        rec = self.booked([qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000), qclass("cms", ["2001:db8:10:1::/64"], 1000)])
        resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 30, 40, "gbps")]})
        self.assertEqual(resp.status_code, 200, resp.body)
        got = json.loads(resp.body)
        self.assertEqual(len(self.sent), 2)
        delta = self.sent[1]
        self.assertEqual(delta.reduction, self.sent[0].addition)
        uri = f"{PREFIX}:service+hostqos:conn+local+{rec['id']}:qos+atlas"
        self.assertIn(f'<{uri}> <http://schemas.ogf.org/mrs/2013/12/topology#maximumCapacity> "40000"', delta.addition)
        self.assertNotIn("qos+cms", delta.addition)
        self.assertEqual((got["state"], got["connection_ids"], got["delta_id"]), ("committed", [uri], delta.id))
        self.assertEqual(got["intent"]["classes"], [{"name": "atlas", "prefixes": ["2001:db8:20:1::/64"], "commit": 30, "max": 40, "unit": "gbps"}])
        self.assertEqual(resp.headers["ETag"], f'"{rec["id"]}-2"')
        entry = got["history"][-1]
        self.assertEqual(([c["name"] for c in entry["old"]["classes"]], entry["new"]["classes"][0]["max"], entry["delta_id"]), (["atlas", "cms"], 40, delta.id))
        self.assertNotIn("_previous", entry)
        self.dbI.update("deltas", [{"id": row["id"], "state": "activated"} for row in self.dbI.get("deltas", search=[["uid", delta.id]])])
        self.setActive({"hostqos": {uri: {}}})
        got = json.loads(self.call(IntentAPI.getIntent, request=FakeRequest(), intent_id=rec["id"]).body)
        self.assertEqual(got["state"], "activated")

    def test_patch_classes_rejected(self):
        """Admin only, If-Match required and current, classes validated and fitted, no change while the last one is pending; nothing is sent."""
        rec = self.booked()
        good = {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)]}
        with self.assertRaises(HTTPException) as ctx:
            self.patch(rec, good, WRITE)
        self.assertEqual(ctx.exception.status_code, 403)
        req = FakeRequest(good, ctype="application/merge-patch+json")
        self.assertEqual(self.call(IntentAPI.patchIntent, request=req, intent_id=rec["id"], ifMatch=None, dry_run=False).status_code, 428)
        self.assertEqual(self.patch(rec, good, etag=f'"{rec["id"]}-7"').status_code, 412)
        for body, status, slug in (
            ({"classes": [qclass("a", ["2001:db8:20:1::/64"], 10, 5)]}, 422, None),
            ({"classes": [qclass("a", ["2001:db8:20:1::/64"], 10), qclass("a", ["2001:db8:10:1::/64"], 10)]}, 422, None),
            ({"classes": [qclass("a", ["2001:db8:20::/48"], 10), qclass("b", ["2001:db8:20:1::/64"], 10)]}, 422, None),
            ({"classes": []}, 422, None),
            ({"classes": None}, 422, None),
            ({}, 422, None),
            ({"classes": [qclass("a", ["2001:db8:99::/64"], 10)]}, 422, "range-not-found"),
            ({"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 200000)]}, 409, "insufficient-bandwidth"),
            ({"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)], "schedule": {"start": "2027-01-15T08:10:00Z"}}, 422, "invalid-schedule"),
        ):
            with self.subTest(body=body):
                resp = self.patch(rec, body)
                self.assertEqual(resp.status_code, status, resp.body)
                if slug:
                    self.assertTrue(json.loads(resp.body)["type"].endswith(slug), resp.body)
        self.dbI.update("deltas", [{"id": self.dbI.get("deltas")[0]["id"], "state": "activating"}])
        resp = self.patch(rec, good)
        self.assertEqual(resp.status_code, 409, resp.body)
        self.assertTrue(json.loads(resp.body)["type"].endswith("change-in-progress"))
        self.assertEqual(len(self.sent), 1)

    def test_patch_classes_on_path_intent(self):
        """A path intent has no classes."""
        rec = self.booked()
        self.dbI.update("intents", [{"uid": rec["id"], "body": json.dumps({"connections": []})}])
        resp = self.patch(rec, {"classes": [qclass("a", ["2001:db8:20:1::/64"], 10)]})
        self.assertEqual(resp.status_code, 422, resp.body)

    def test_patch_classes_dry_run(self):
        """A dry run returns the new placement without counting the intent's own classes and changes nothing."""
        rec = self.booked()
        resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 90000, 100000)]}, dry_run=True)
        self.assertEqual(resp.status_code, 200, resp.body)
        doc = json.loads(resp.body)
        self.assertNotIn("_internal", doc)
        self.assertEqual(sorted((p["node"], p["commit"]) for p in doc["classes"][0]["placement"]), [("dtn1", 64200), ("dtn2", 25700)])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.dbI.get("intents")[0]["version"], 1)
        self.assertEqual(self.patch(rec, {"schedule": {"end": None}}, dry_run=True).status_code, 422)

    def test_failed_change_restores_classes(self):
        """When the change delta fails in PolicyService, the record goes back to the booked classes and shows the error."""
        rec = self.booked()
        first = self.dbI.get("intents")[0]
        resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)]})
        self.assertEqual(resp.status_code, 200, resp.body)
        self.dbI.update("deltas", [{"id": row["id"], "state": "failed", "error": json.dumps("no room")} for row in self.dbI.get("deltas", search=[["uid", self.sent[1].id]])])
        self.setActive({"hostqos": {rec["connection_ids"][0]: {}}})
        got = self.call(IntentAPI.getIntent, request=FakeRequest(), intent_id=rec["id"])
        doc = json.loads(got.body)
        self.assertEqual((doc["state"], doc["error"], doc["delta_id"]), ("activated", "change failed: no room", first["deltaid"]))
        self.assertEqual(doc["intent"]["classes"][0]["commit"], 30000)
        self.assertEqual(doc["history"][-1]["error"], "no room")
        self.assertEqual(got.headers["ETag"], f'"{rec["id"]}-3"')
        row = self.dbI.get("intents")[0]
        self.assertEqual((row["resolved"], row["connids"]), (first["resolved"], first["connids"]))

    def test_patch_classes_and_schedule(self):
        """Classes and schedule in one PATCH: history has both, _previous keeps the window, and a failed change delta restores it."""
        rec = self.booked()
        first = self.dbI.get("intents")[0]
        resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)], "schedule": {"end": "2027-01-20T00:00:00Z"}})
        self.assertEqual(resp.status_code, 200, resp.body)
        old = IntentAPI._schedule(first["starttime"], first["endtime"])
        entry = json.loads(resp.body)["history"][-1]
        self.assertEqual((entry["old"]["schedule"], entry["new"]["schedule"]), (old, {"start": old["start"], "end": "2027-01-20T00:00:00Z"}))
        self.assertEqual((entry["old"]["classes"][0]["commit"], entry["new"]["classes"][0]["commit"]), (30000, 1000))
        previous = json.loads(self.dbI.get("intents")[0]["history"])[-1]["_previous"]
        self.assertEqual((previous["starttime"], previous["endtime"]), (first["starttime"], first["endtime"]))
        self.dbI.update("deltas", [{"id": row["id"], "state": "failed", "error": json.dumps("no room")} for row in self.dbI.get("deltas", search=[["uid", self.sent[1].id]])])
        doc = json.loads(self.call(IntentAPI.getIntent, request=FakeRequest(), intent_id=rec["id"]).body)
        self.assertEqual((doc["schedule"], doc["intent"]["classes"][0]["commit"], doc["error"]), (old, 30000, "change failed: no room"))
        row = self.dbI.get("intents")[0]
        self.assertEqual((row["starttime"], row["endtime"]), (first["starttime"], first["endtime"]))

    def test_patch_classes_unexpected_error(self):
        """An unexpected error while building the change delta returns 500 and sends and stores nothing."""
        rec = self.booked()
        with mock.patch.object(IntentAPI, "buildHostQoSDelta", side_effect=RuntimeError("boom")), mock.patch.object(IntentAPI, "log") as log:
            resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)]})
        self.assertEqual((resp.status_code, self.slug(resp)), (500, "internal-error"), resp.body)
        log.exception.assert_called_once()
        row = self.dbI.get("intents")[0]
        self.assertEqual((len(self.sent), row["version"], row["state"]), (1, 1, "committed"))

    async def _slowPolicy(self, request, deps, sitename, item):
        """Accept a delta after yielding (a reduction-only delta waits longest), so concurrent requests interleave."""
        await asyncio.sleep(0.05 if item.reduction and not item.addition else 0.02)
        return await self._policyService(request, deps, sitename, item)

    async def _rejectPolicy(self, _request, _deps, _sitename, item):
        """Reject every delta."""
        self.sent.append(item)
        return {"State": "failed", "Error": "no room"}

    def concurrently(self, first, second, inFlight=False):
        """Run two (handler, kwargs) endpoint calls in one event loop while PolicyService yields; with inFlight the second starts once the first holds the row."""
        IntentAPI._submitToPolicyService.side_effect = self._slowPolicy

        async def later(handler, kwargs):
            """Run handler, waiting first until the earlier call holds the row when inFlight is set."""
            while inFlight and self.dbI.get("intents")[-1]["state"] != "submitting":
                await asyncio.sleep(0.001)
            return await handler(sitename=SITE, deps=self.deps(ADMIN), _forbid=None, **kwargs)

        async def run():
            """Run both calls concurrently."""
            return await asyncio.gather(first[0](sitename=SITE, deps=self.deps(ADMIN), _forbid=None, **first[1]), later(*second))

        return asyncio.run(run())

    @staticmethod
    def patchCall(rec, obj, etag=None):
        """(patchIntent, kwargs) for concurrently."""
        return IntentAPI.patchIntent, {"request": FakeRequest(obj, ctype="application/merge-patch+json"), "intent_id": rec["id"], "ifMatch": etag or f'"{rec["id"]}-1"', "dry_run": False}

    @staticmethod
    def deleteCall(rec):
        """(deleteIntent, kwargs) for concurrently."""
        return IntentAPI.deleteIntent, {"request": FakeRequest(), "intent_id": rec["id"]}

    @staticmethod
    def slug(resp):
        """Problem type slug of a response."""
        return json.loads(resp.body)["type"].rsplit("/", 1)[-1]

    def test_concurrent_patches_same_etag(self):
        """Two class changes with the same If-Match: one wins, the other is refused (409 or 412, by timing) and sends nothing."""
        rec = self.booked()
        r1, r2 = self.concurrently(self.patchCall(rec, {"classes": [qclass("b1", ["2001:db8:20:1::/64"], 1000)]}), self.patchCall(rec, {"classes": [qclass("b2", ["2001:db8:20:1::/64"], 1000)]}))
        # The loser sees either the claim (409) or the bumped version (412), depending on when it reads the row.
        self.assertEqual(r1.status_code, 200, r1.body)
        self.assertIn((r2.status_code, self.slug(r2)), ((409, "change-in-progress"), (412, "etag-mismatch")), r2.body)
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("qos+b2", self.sent[1].addition)
        row = self.dbI.get("intents")[0]
        self.assertEqual((row["state"], row["version"], [c["name"] for c in json.loads(row["body"])["classes"]], len(json.loads(row["history"]))), ("committed", 2, ["b1"], 1))

    def test_concurrent_delete_and_patch(self):
        """A class change arriving while a DELETE is in flight is refused, so the model never keeps an orphan class."""
        rec = self.booked()
        rd, rp = self.concurrently(self.deleteCall(rec), self.patchCall(rec, {"classes": [qclass("cms", ["2001:db8:20:1::/64"], 1000)]}))
        self.assertEqual(rd.status_code, 202, rd.body)
        self.assertIn(rp.status_code, (409, 412), rp.body)
        self.assertEqual((len(self.sent), self.sent[1].reduction, self.sent[1].addition), (2, self.sent[0].addition, None))
        self.assertEqual(self.dbI.get("intents")[0]["state"], "deleting")

    def test_concurrent_patch_and_delete(self):
        """A DELETE arriving while a class change is in flight gets 409 change-in-progress and sends nothing."""
        rec = self.booked()
        rp, rd = self.concurrently(self.patchCall(rec, {"classes": [qclass("cms", ["2001:db8:20:1::/64"], 1000)]}), self.deleteCall(rec), inFlight=True)
        self.assertEqual((rp.status_code, rd.status_code, self.slug(rd)), (200, 409, "change-in-progress"), (rp.body, rd.body))
        self.assertEqual((len(self.sent), self.dbI.get("intents")[0]["state"]), (2, "committed"))

    def test_failed_send_releases_claim(self):
        """A rejected change or delete leaves the row as it was, so the same If-Match and a later DELETE still work."""
        rec = self.booked()
        IntentAPI._submitToPolicyService.side_effect = self._rejectPolicy
        resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)]})
        self.assertEqual((resp.status_code, self.slug(resp)), (409, "delta-rejected"), resp.body)
        resp = self.call(IntentAPI.deleteIntent, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual((resp.status_code, self.slug(resp)), (409, "delta-rejected"), resp.body)
        row = self.dbI.get("intents")[0]
        self.assertEqual((row["state"], row["version"]), ("committed", 1))
        IntentAPI._submitToPolicyService.side_effect = self._policyService
        self.assertEqual(self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)]}).status_code, 200)

    def test_stale_claim_recovered(self):
        """A row left submitting by a worker that died during a change is usable again after the stale timeout."""
        rec = self.booked()
        self.dbI.update("intents", [{"uid": rec["id"], "state": "submitting", "version": 2, "updatedate": NOW - 30}])
        resp = self.call(IntentAPI.deleteIntent, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual((resp.status_code, self.slug(resp)), (409, "change-in-progress"), resp.body)
        self.dbI.update("intents", [{"uid": rec["id"], "updatedate": NOW - 3600}])
        resp = self.call(IntentAPI.deleteIntent, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual(resp.status_code, 202, resp.body)
        self.assertEqual(self.sent[-1].reduction, self.sent[0].addition)

    def test_change_pending_blocks_delete_and_schedule(self):
        """While a class change is not active, DELETE and a schedule PATCH get 409; once the change fails, DELETE removes the restored class."""
        rec = self.booked()
        resp = self.patch(rec, {"classes": [qclass("cms", ["2001:db8:20:1::/64"], 1000)]})
        self.assertEqual(resp.status_code, 200, resp.body)
        etag = resp.headers["ETag"]
        resp = self.call(IntentAPI.deleteIntent, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual((resp.status_code, self.slug(resp)), (409, "change-in-progress"), resp.body)
        resp = self.patch(rec, {"schedule": {"end": "2027-03-01T00:00:00Z"}}, etag=etag)
        self.assertEqual((resp.status_code, self.slug(resp)), (409, "change-in-progress"), resp.body)
        self.assertEqual((len(self.sent), self.dbI.count("instancestartend")), (2, 0))
        self.dbI.update("deltas", [{"id": row["id"], "state": "failed", "error": json.dumps("no room")} for row in self.dbI.get("deltas", search=[["uid", self.sent[1].id]])])
        resp = self.call(IntentAPI.deleteIntent, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual(resp.status_code, 202, resp.body)
        self.assertEqual(self.sent[-1].reduction, self.sent[0].addition)

    def test_path_intent_write_permission(self):
        """Path intents still accept POST and DELETE from a write user; only host QoS needs admin."""
        path = {"connections": [{"name": "c", "terminals": [{"node": "a", "port": "p"}, {"node": "b", "port": "q"}]}]}
        resolved = {"connections": [{"_internal": {"start": NOW, "end": NO_END}}]}
        with mock.patch.object(IntentAPI, "_resolveAndSubmit", new=mock.AsyncMock(return_value=(resolved, "d1", ["urn:c1"], ""))):
            resp = self.submit(path, WRITE)
        self.assertEqual(resp.status_code, 202, resp.body)
        rec = json.loads(resp.body)
        self.dbI.update("intents", [{"uid": rec["id"], "state": "failed"}])
        resp = self.call(IntentAPI.deleteIntent, WRITE, request=FakeRequest(), intent_id=rec["id"])
        self.assertEqual((resp.status_code, json.loads(resp.body)["state"]), (202, "deleted"), resp.body)

    def test_patch_classes_scheduled(self):
        """A booked intent that has not started takes a class change and keeps its schedule."""
        rec = json.loads(self.submit(self.body()).body)
        self.dbI.update("deltas", [{"id": self.dbI.get("deltas")[0]["id"], "state": "activated"}])
        self.assertEqual(json.loads(self.call(IntentAPI.getIntent, request=FakeRequest(), intent_id=rec["id"]).body)["state"], "scheduled")
        resp = self.patch(rec, {"classes": [qclass("atlas", ["2001:db8:20:1::/64"], 1000)]})
        self.assertEqual(resp.status_code, 200, resp.body)
        got = json.loads(resp.body)
        self.assertEqual((got["state"], got["schedule"]["start"], got["schedule"]["end"]), ("committed", SCHEDULE["start"], SCHEDULE["end"]))
        self.assertIn('"1000"', self.sent[1].addition)


def policy(hosts, dbI=None):
    """PolicyService without __init__: prefixes, hosts, default lifetime and bandwidth."""
    pol = PolicyService.__new__(PolicyService)
    pol.prefixes, pol.hosts, pol.dbI, pol.logger = dict(PREFIXES), hosts, dbI, mock.Mock()
    pol.startend = {"default": {"start": 0, "end": NO_END}}
    pol.defaultBW = {"availableCapacity": 100, "granularity": 100, "maximumCapacity": 100, "priority": 0, "reservableCapacity": 100, "type": "bestEffort", "unit": "mbps"}
    return pol


class ModelWriter(DeltaInfo, RDFHelper):
    """LookUpService model parts without __init__."""


def writer(output):
    """ModelWriter with an empty graph and the given activeDeltas output."""
    out = ModelWriter.__new__(ModelWriter)  # skipcq: PYL-E1120
    out.prefixes, out.newGraph, out._addedTriples, out.logger = dict(PREFIXES), Graph(), set(), mock.Mock()
    out.activeDeltas = {"output": output}
    return out


def parsed(graph, hosts):
    """Run the PolicyService host QoS parser with default lifetimes and bandwidth."""
    pol = policy(hosts)
    return pol._addDefaultTimeBWWrap(pol._parseHostQoS(graph, {}))


def deltaGraph(body, uid="u1"):
    """Resolve a request and return (state, class URIs, delta graph)."""
    state = siteState()
    ntriples, uris = buildHostQoSDelta(state, resolve(state, body), uid)
    graph = Graph()
    graph.parse(data=ntriples, format="nt")
    return state, uris, graph


class PolicyParseTest(unittest.TestCase):
    """Delta triples to activeDeltas output and back into the model."""

    def test_parse_site_scope(self):
        """Classes land under the site scope with service values, prefix lists, tag and lifetime at both levels."""
        state, uris, graph = deltaGraph(qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000)], schedule={"start": "2027-01-15T08:10:00Z", "end": "2027-01-16T08:00:00Z"}))
        out = parsed(graph, state.hosts)
        entry = out["hostqos"][uris[0]]
        item = entry["site"]["qos"]
        self.assertEqual(item["name"], "atlas")
        self.assertEqual(item["hasNetworkAddress"]["ipv6-prefix-list"]["value"], ["2001:db8:20:1::/64"])
        self.assertEqual((item["hasService"]["type"], item["hasService"]["reservableCapacity"], item["hasService"]["maximumCapacity"]), ("softCapped", 30000, 60000))
        self.assertEqual(item["_params"]["tag"], "local+u1")
        self.assertEqual((entry["_params"]["existsDuring"]["start"], entry["_params"]["existsDuring"]["end"]), (1800000600, 1800086400))
        classes = activeClasses(hostsState(state.hosts, out, NOW), 0, NO_END)
        self.assertEqual([(c["name"], c["scope"], c["commit_mbps"], c["max_mbps"], c["prefixes"]) for c in classes], [("atlas", "site", 30000, 60000, ["2001:db8:20:1::/64"])])

    def test_parse_host_scope(self):
        """A host-scope class is parsed under the hostname."""
        state, uris, graph = deltaGraph(qosIntent([qclass("a", ["2001:db8:10:1::/64"], 1000)], host="dtn1"))
        self.assertEqual(list(parsed(graph, state.hosts)["hostqos"][uris[0]]), ["_params", "dtn1"])

    def test_turtle_templates(self):
        """The Turtle delta templates in test/ parse into the classes they describe, in the scope they claim."""
        hosts = siteState().hosts
        for fname, scope, names in (("hostqos-delta-site.ttl", "site", {"atlas", "cms"}), ("hostqos-delta-host.ttl", "dtn1", {"ns-a"})):
            graph = Graph()
            graph.parse(os.path.join(os.path.dirname(os.path.abspath(__file__)), fname), format="turtle")
            out = parsed(graph, hosts)
            self.assertEqual({entry[scope]["qos"]["name"] for entry in out["hostqos"].values()}, names, fname)

    def test_prometheus_report(self):
        """The Frontend metrics report each class with action hostqos, its rolled-up state and its bandwidth values."""
        out = hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000)
        uri = next(iter(out["hostqos"]))
        out["hostqos"][uri]["site"]["qos"]["_params"]["networkstatus"] = "activate-error"
        reports = [item for item in ActiveWrapper().generateReport({"output": out}) if item.get("key2") == "qos"]
        self.assertEqual([(item["action"], item["key0"], item["key1"], item["networkstatus"]) for item in reports if "uri" not in item], [("hostqos", uri, "site", "activate-error")])
        self.assertEqual([(item["uri"], item["reservableCapacity"], item["maximumCapacity"]) for item in reports if "uri" in item], [(uri, 30000, 60000)])

    def test_vsw_ignores_prefix_lists(self):
        """Without prefixLists, _hasNetwork keeps skipping prefix lists."""
        _state, uris, graph = deltaGraph(qosIntent([qclass("a", ["2001:db8:10:1::/64"], 1000)]))
        out = {}
        policy({})._hasNetwork(graph, URIRef(uris[0]), out)
        self.assertEqual(out["hasNetworkAddress"], {})

    def test_model_roundtrip(self):
        """LookUpService writes the active class back into the model and PolicyService reads the same class and status from it."""
        state, uris, graph = deltaGraph(qosIntent([qclass("atlas", ["2001:db8:20:1::/64", "2001:db8:10:1::/64"], 30000, 60000)]))
        out = parsed(graph, state.hosts)
        out["hostqos"][uris[0]]["site"]["qos"]["_params"]["networkstatus"] = "activated"
        model = writer(out)
        model.addHostQoSInfo()
        again = parsed(model.newGraph, state.hosts)
        first, second = out["hostqos"][uris[0]]["site"]["qos"], again["hostqos"][uris[0]]["site"]["qos"]
        for key in ("name", "hasService", "hasNetworkAddress"):
            self.assertEqual(first[key], second[key], key)
        self.assertEqual(second["_params"]["networkstatus"], "activated")
        self.assertEqual(second["_params"]["tag"], "local+u1")
        self.assertEqual(first["_params"]["existsDuring"]["end"], second["_params"]["existsDuring"]["end"])

    def test_model_change_in_place(self):
        """A change delta (reduction of the booked classes, addition of the new ones) on the LookUpService model leaves one class with the new rates only."""
        body = qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 30000, 60000), qclass("cms", ["2001:db8:10:1::/64"], 1000)])
        state, uris, graph = deltaGraph(body)
        out = parsed(graph, state.hosts)
        out["hostqos"][uris[0]]["site"]["qos"]["_params"]["networkstatus"] = "activated"
        model = writer(out)
        model.addHostQoSInfo()
        oldNt, _ = buildHostQoSDelta(state, resolve(state, body), "u1")
        newNt, newUris = buildHostQoSDelta(state, resolve(state, qosIntent([qclass("atlas", ["2001:db8:20:1::/64"], 20000, 40000)])), "u1")
        pol = policy(state.hosts)
        again = parsed(pol._addDeltasToModel(model.newGraph, {"reduction": oldNt, "addition": newNt}), state.hosts)
        self.assertEqual((newUris, list(again["hostqos"])), ([uris[0]], [uris[0]]))
        item = again["hostqos"][uris[0]]["site"]["qos"]
        self.assertEqual((item["hasService"]["reservableCapacity"], item["hasService"]["maximumCapacity"]), (20000, 40000))
        bwuri = URIRef(uris[0])
        for pred in (MRS.reservableCapacity, MRS.availableCapacity, MRS.maximumCapacity, MRS.type, MRS.tag):
            self.assertEqual(len(list(model.newGraph.objects(bwuri, pred))), 1, pred)

    def test_advertise(self):
        """Site and host hostqos services hang off the topology and host nodes."""
        model = writer({})
        model._addHostQoSService()
        model._addHostQoSService(hostname="dtn1")
        graph, site = model.newGraph, URIRef(PREFIX)
        self.assertIn((site, NML.hasService, URIRef(f"{PREFIX}:service+hostqos")), graph)
        self.assertIn((URIRef(f"{PREFIX}:dtn1"), NML.hasService, URIRef(f"{PREFIX}:dtn1:service+hostqos")), graph)
        self.assertIn((URIRef(f"{PREFIX}:dtn1:service+hostqos"), RDF.type, NML.Service), graph)
        self.assertEqual(graph.value(URIRef(f"{PREFIX}:service+hostqos"), MRS.type), Literal("hostqos"))


class StateRecordTest(unittest.TestCase):
    """recordDeltaStates for host QoS reports."""

    def setUp(self):
        """Create the deltatimestates table and a PolicyService over the fixture hosts."""
        self.dbI = dbinterface()
        Base.metadata.create_all(self.dbI.db.engine, tables=[REGISTRY["deltatimestates"].__table__])
        self.pol = policy(siteState().hosts, self.dbI)
        patch = mock.patch("SiteFE.PolicyService.policyService.getUTCnow", return_value=NOW)
        patch.start()
        self.addCleanup(patch.stop)
        self.output = hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000)
        self.uri = next(iter(self.output["hostqos"]))

    def report(self, host, state, port="enp1"):
        """Insert one Agent report."""
        self.dbI.insert("deltatimestates", [{"insertdate": NOW, "uuid": self.uri, "uuidtype": "hostqos", "hostname": host, "hostport": port, "uuidstate": state}])

    def run_states(self, previous=None):
        """Run recordDeltaStates and return the class _params."""
        old = copy.deepcopy(self.output)
        if previous is not None:
            old["hostqos"][self.uri]["site"]["qos"]["_params"]["hoststates"] = previous
        self.pol.currentActive = {"output": old}
        self.pol.newActive = {"output": copy.deepcopy(self.output)}
        changed = self.pol.recordDeltaStates()
        return changed, self.pol.newActive["output"]["hostqos"][self.uri]["site"]["qos"]["_params"]

    def test_rollup(self):
        """Previous states are kept, new reports win, NICs that no longer carry the class are dropped."""
        self.report("dtn2", "activated")
        changed, params = self.run_states({"dtn1": {"enp1": "activated"}, "dtn9": {"enp1": "activated"}, "dtn2": {"enp1": "activate-error"}})
        self.assertTrue(changed)
        self.assertEqual(params["hoststates"], {"dtn1": {"enp1": "activated"}, "dtn2": {"enp1": "activated"}})
        self.assertEqual(params["networkstatus"], "activated")
        self.assertEqual(self.dbI.get("deltatimestates"), [])

    def test_error_and_partial(self):
        """One error fails the class; one host still missing keeps it activating."""
        self.report("dtn2", "activate-error")
        _changed, params = self.run_states({"dtn1": {"enp1": "activated"}})
        self.assertEqual(params["networkstatus"], "activate-error")
        self.report("dtn2", "deactivated")
        _changed, params = self.run_states({"dtn1": {"enp1": "activated"}})
        self.assertEqual(params["networkstatus"], "activating")


class ConflictTest(unittest.TestCase):
    """ConflictChecker for host QoS deltas."""

    def setUp(self):
        """Build a ConflictChecker without running its constructor."""
        self.checker = ConflictChecker.__new__(ConflictChecker)
        self.checker.logger, self.checker.newid, self.checker.oldid, self.checker.checkmethod = mock.Mock(), "", "", ""
        self.cls = SimpleNamespace(hosts=siteState().hosts, prefixes={"site": PREFIX})
        patch = mock.patch("SiteFE.PolicyService.deltachecks.getUTCnow", return_value=NOW)
        patch.start()
        self.addCleanup(patch.stop)

    def check(self, newConfig, oldConfig=None):
        """Run checkConflicts for a new delta."""
        return self.checker.checkConflicts(self.cls, newConfig, oldConfig or {}, True)

    @staticmethod
    def merged(*entries):
        """Merge hostqos outputs."""
        return {"hostqos": {uri: val for entry in entries for uri, val in entry["hostqos"].items()}}

    def test_new_class_fits(self):
        """A new site class that lands on live hosts and fits passes."""
        self.check(hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000, uid="n1"))

    def test_range_not_found(self):
        """A SENSE-O style class for a range no host carries is rejected."""
        with self.assertRaisesRegex(OverlapException, "No live host with QoS enabled carries 2001:db8:99::/64"):
            self.check(hostqosEntry(["2001:db8:99::/64"], 1000, 1000, uid="n1"))

    def test_classes_of_one_delta_add_up(self):
        """Two new host classes on dtn1 (60G each on a 100G NIC): the second one fails."""
        new = self.merged(hostqosEntry(["2001:db8:10:1::/64"], 60000, 60000, "dtn1", "n1"), hostqosEntry(["2001:db8:20:1::/64"], 60000, 60000, "dtn1", "n2"))
        with self.assertRaisesRegex(OverlapException, "Insufficient bandwidth on dtn1 enp1"):
            self.check(new)

    def test_unchanged_not_rechecked_modified_is(self):
        """An unchanged class is not checked again; a modified one is."""
        old = hostqosEntry(["2001:db8:99::/64"], 1000, 1000, uid="o1")
        new = copy.deepcopy(old)
        stored = next(iter(old["hostqos"].values()))["site"]["qos"]["_params"]
        stored.update({"hoststates": {"dtn1": {"enp1": "activated"}}, "networkstatus": "activated"})
        self.check(copy.deepcopy(new), old)
        next(iter(new["hostqos"].values()))["site"]["qos"]["hasService"]["reservableCapacity"] = 2000
        with self.assertRaises(OverlapException):
            self.check(new, old)

    def test_modified_class_not_counted_twice(self):
        """A host class grown from 60G to 90G on a 100G NIC fits: its old rate is not counted next to the new one."""
        old = hostqosEntry(["2001:db8:10:1::/64"], 60000, 60000, "dtn1", "o1")
        new = copy.deepcopy(old)
        next(iter(new["hostqos"].values()))["dtn1"]["qos"]["hasService"].update({"reservableCapacity": 90000, "maximumCapacity": 90000})
        self.check(new, old)
        next(iter(new["hostqos"].values()))["dtn1"]["qos"]["hasService"].update({"reservableCapacity": 110000, "maximumCapacity": 110000})
        with self.assertRaisesRegex(OverlapException, "Insufficient bandwidth on dtn1 enp1"):
            self.check(new, old)

    def test_vlan_check_counts_hostqos(self):
        """A VLAN request on dtn1 enp1 sees the 21.4G share of a 30G site class over 100G + 40G."""
        used = self.checker._hostQoSUsed(self.cls, "dtn1", "enp1", {"_params": copy.deepcopy(ALWAYS)}, hostqosEntry(["2001:db8:20:1::/64"], 30000, 60000))
        self.assertEqual(used, 21400)

    def test_expired_cleanup(self):
        """checkActiveConfig drops ended classes."""
        conf = hostqosEntry(["2001:db8:20:1::/64"], 1000, 1000)
        uri = next(iter(conf["hostqos"]))
        conf["hostqos"][uri]["_params"]["existsDuring"]["end"] = NOW - 10
        newconf, cleaned = self.checker.checkActiveConfig(conf)
        self.assertEqual((cleaned, newconf["hostqos"]), ([uri], {}))


if __name__ == "__main__":
    unittest.main()
