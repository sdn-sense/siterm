#!/usr/bin/env python3
"""Path builder delta generation: N-Triples addition delta for a resolved connection."""

from rdflib import RDF, Graph, Literal, Namespace, URIRef
from rdflib.namespace import XSD
from SiteFE.Intents.models import IntentError
from SiteFE.Intents.network import SiteState, _dict, sitePrefix
from SiteRMLibs.ipaddr import ipVersion, validMRMLName
from SiteRMLibs.MainUtilities import convertTSToDatetime

MRS = Namespace("http://schemas.ogf.org/mrs/2013/12/topology#")
NML = Namespace("http://schemas.ogf.org/nml/2013/03/base#")
VLAN_TYPE = URIRef("http://schemas.ogf.org/nml/2012/10/ethernet#vlan")
# Resolved documents with this _internal.vlanportLayout get one vlanport per connection; older ones keep <port>:vlanport+<vlan>.
CONN_LAYOUT = "conn"


def _ts(value: int) -> Literal:
    """Format epoch seconds as the model's UTC timestamp."""
    return Literal(convertTSToDatetime(value))


def _lifetime(graph: Graph, owner: URIRef, start: int, end: int) -> None:
    """Add an nml:Lifetime to owner."""
    life = URIRef(f"{owner}:lifetime")
    graph.add((owner, NML.existsDuring, life))
    graph.add((life, RDF.type, NML.Lifetime))
    graph.add((life, NML.start, _ts(start)))
    graph.add((life, NML.end, _ts(end)))


def _vlanPort(graph: Graph, port: dict, vlan: int, bw: dict, tag: str, window: tuple[int, int], connSeg: str = "") -> URIRef:
    """Add one vlanport (<port><connSeg>:vlanport+<vlan>) with label, bandwidth service, optional address, lifetime and tag."""
    porturi = URIRef(port["uri"])
    vport = URIRef(f"{porturi}{connSeg}:vlanport+{vlan}")
    graph.add((porturi, NML.hasBidirectionalPort, vport))
    graph.add((vport, RDF.type, NML.BidirectionalPort))
    label = URIRef(f"{vport}:label+{vlan}")
    graph.add((vport, NML.hasLabel, label))
    graph.add((label, RDF.type, NML.Label))
    graph.add((label, NML.labeltype, VLAN_TYPE))
    graph.add((label, NML.value, Literal(str(vlan))))
    svc = URIRef(f"{vport}:service+bw")
    graph.add((vport, NML.hasService, svc))
    graph.add((svc, RDF.type, MRS.BandwidthService))
    graph.add((svc, MRS.type, Literal(bw["qos_class"])))
    graph.add((svc, MRS.unit, Literal("mbps")))
    graph.add((svc, MRS.priority, Literal("0")))
    graph.add((svc, MRS.granularity, Literal("100")))
    if bw["qos_class"] != "bestEffort":
        for key in ("reservableCapacity", "maximumCapacity", "availableCapacity"):
            graph.add((svc, MRS[key], Literal(int(bw["capacity"]), datatype=XSD.long)))
    if port.get("ip"):
        kind = f"ipv{ipVersion(port['ip'])}-address"
        addr = URIRef(f"{vport}:{kind}+{validMRMLName(port['ip'])}")
        graph.add((vport, MRS.hasNetworkAddress, addr))
        graph.add((addr, RDF.type, MRS.NetworkAddress))
        graph.add((addr, MRS.type, Literal(kind)))
        graph.add((addr, MRS.value, Literal(port["ip"])))
    _lifetime(graph, vport, *window)
    graph.add((vport, MRS.tag, Literal(tag)))
    return vport


def buildDelta(state: SiteState, resolved: dict, connuuid: str) -> tuple[str, list[str]]:
    """Return (N-Triples, subnet URIs) of the addition delta for resolved['connections'][0]."""
    conn = resolved["connections"][0]
    internal = conn["_internal"]
    window = (internal["start"], internal["end"])
    prefix, vlan, tag = sitePrefix(state), conn["vlan_tag"], f"local+{connuuid}"
    bw = {"qos_class": conn["bandwidth"]["qos_class"], "capacity": conn["bandwidth"]["capacity"]}
    graph = Graph()
    graph.bind("mrs", MRS)
    graph.bind("nml", NML)
    vports, bySwitch = {}, {}
    connSeg = f":conn+{tag}" if internal.get("vlanportLayout") == CONN_LAYOUT else ""
    for port in internal["ports"]:
        vport = _vlanPort(graph, port, vlan, bw, tag, window, connSeg)
        vports[(port["node"], port["port"])] = vport
        if port["role"] == "switch":
            bySwitch.setdefault(port["node"], []).append(vport)
    subnets = []
    for switch, ports in bySwitch.items():
        if _dict(state.main.get(switch)).get("vsw") != switch:
            raise IntentError(
                422, "no-vsw", "No vsw", f"Switch {switch} has no vsw entry equal to its name", [{"pointer": "/connections/0/terminals", "detail": f"vsw of {switch} must equal {switch}"}]
            )
        vsw = URIRef(f"{prefix}:{switch}:service+vsw")
        subnet = URIRef(f"{vsw}:conn+local+{connuuid}:vlan+{vlan}")
        subnets.append(str(subnet))
        graph.add((vsw, MRS.providesSubnet, subnet))
        graph.add((subnet, RDF.type, MRS.SwitchingSubnet))
        graph.add((subnet, NML.belongsTo, vsw))
        graph.add((subnet, NML.encoding, VLAN_TYPE))
        graph.add((subnet, NML.labelSwapping, Literal("false")))
        graph.add((subnet, MRS.tag, Literal(tag)))
        _lifetime(graph, subnet, *window)
        for vport in ports:
            graph.add((subnet, NML.hasBidirectionalPort, vport))
    for local, remote in internal["links"]:
        va, vb = vports[(local["node"], local["port"])], vports[(remote["node"], remote["port"])]
        graph.add((va, NML.isAlias, vb))
        graph.add((vb, NML.isAlias, va))
    try:
        return graph.serialize(format="ntriples"), subnets
    except Exception as ex:
        raise IntentError(500, "delta-build-failed", "Delta build failed", "The delta could not be serialized.") from ex


def hostQoSService(state: SiteState, host: str | None) -> str:
    """Return the URI of the site (host None) or host hostqos service."""
    return f"{sitePrefix(state)}:{host}:service+hostqos" if host else f"{sitePrefix(state)}:service+hostqos"


def buildHostQoSDelta(state: SiteState, resolved: dict, uid: str) -> tuple[str, list[str]]:
    """Return (N-Triples, class URIs) of the addition delta of a resolved host QoS intent; one BandwidthService per class."""
    internal = resolved["_internal"]
    window, tag = (internal["start"], internal["end"]), f"local+{uid}"
    svcuri = URIRef(hostQoSService(state, resolved["host"]))
    graph = Graph()
    graph.bind("mrs", MRS)
    graph.bind("nml", NML)
    uris = []
    for cls in internal["classes"]:
        bwuri = URIRef(f"{svcuri}:conn+{tag}:qos+{cls['name']}")
        uris.append(str(bwuri))
        graph.add((svcuri, NML.hasService, bwuri))
        graph.add((bwuri, RDF.type, MRS.BandwidthService))
        graph.add((bwuri, NML.name, Literal(cls["name"])))
        graph.add((bwuri, MRS.tag, Literal(tag)))
        graph.add((bwuri, MRS.type, Literal("guaranteedCapped" if cls["commit_mbps"] == cls["max_mbps"] else "softCapped")))
        graph.add((bwuri, MRS.unit, Literal("mbps")))
        graph.add((bwuri, MRS.priority, Literal("0")))
        graph.add((bwuri, MRS.granularity, Literal("100")))
        for key, val in (("reservableCapacity", cls["commit_mbps"]), ("availableCapacity", cls["commit_mbps"]), ("maximumCapacity", cls["max_mbps"])):
            graph.add((bwuri, MRS[key], Literal(int(val), datatype=XSD.long)))
        for version in (6, 4):
            values = [prefix for prefix in cls["prefixes"] if ipVersion(prefix) == version]
            if values:
                addr = URIRef(f"{bwuri}:ipv{version}-prefix-list")
                graph.add((bwuri, MRS.hasNetworkAddress, addr))
                graph.add((addr, RDF.type, MRS.NetworkAddress))
                graph.add((addr, MRS.type, Literal(f"ipv{version}-prefix-list")))
                graph.add((addr, MRS.value, Literal(",".join(values))))
        _lifetime(graph, bwuri, *window)
    try:
        return graph.serialize(format="ntriples"), uris
    except Exception as ex:
        raise IntentError(500, "delta-build-failed", "Delta build failed", "The delta could not be serialized.") from ex
