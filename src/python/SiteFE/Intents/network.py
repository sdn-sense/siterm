#!/usr/bin/env python3
"""Path builder network view: site state, port facts, reservations, link graph and RFC 8345 export."""

import ipaddress
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any

from SiteRMLibs.ArchifyTopology import portKey
from SiteRMLibs.BWService import BWService
from SiteRMLibs.ipaddr import replaceSpecialSymbols

NO_END = 2147483647
BW_CLASSES = ("guaranteedCapped", "softCapped", "bestEffort")
CONN_KEYS = ("vsw", "singleport", "kube")
DEFAULT_MAX_POLICY_RATE = 268000
SWITCH_GRANULARITY = 100
MAX_VLAN = 4094
MAX_IPV6_COUNT = 2**32
IPV6_MAX_PREFIXLEN = 64  # mirrors deltachecks.IPV6_MIN_PREFIXLEN: ConflictChecker rejects longer IPv6 prefixes
PORT_NAME_RE = re.compile(r"[A-Za-z0-9_.+-]+")  # what a model port name may contain after replaceSpecialSymbols


@dataclass
class SiteState:
    """Read-only snapshot of one site used by the path builder."""

    sitename: str
    main: dict
    switchports: dict
    hosts: dict
    topology: dict
    active: dict
    now: int
    prefixSite: str = "urn:ogf:network"
    cache: dict = field(default_factory=dict, repr=False, compare=False)


def _dict(value) -> dict:
    """Return value when it is a dict, else an empty dict (all site inputs are untrusted)."""
    return value if isinstance(value, dict) else {}


def _natural(text) -> list:
    """Sort key that orders Ethernet2 before Ethernet10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", str(text))]


def _toInt(value, default=None):
    """Convert to int or return default."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parseVlans(value) -> list[int]:
    """Parse ints, 'a-b,c' strings and lists (nested [a, b] pairs are ranges) into a sorted VLAN list."""
    out = set()

    def _add(lo, hi):
        """Add lo..hi to out when it is a valid VLAN range."""
        if lo is not None and hi is not None and 1 <= lo <= hi <= MAX_VLAN:
            out.update(range(lo, hi + 1))

    def _walk(item, nested=False):
        """Add the VLANs in item to out; inside a list, a pair of ints is a range."""
        if isinstance(item, bool):
            return
        if isinstance(item, int):
            _add(item, item)
        elif isinstance(item, str):
            for part in item.split(","):
                lo, _, hi = part.strip().partition("-")
                _add(_toInt(lo), _toInt(hi) if hi else _toInt(lo))
        elif isinstance(item, (list, tuple)):
            if nested and len(item) == 2 and all(isinstance(val, int) for val in item):
                _add(item[0], item[1])
                return
            for sub in item:
                _walk(sub, True)

    _walk(value)
    return sorted(out)


def compactVlans(vlans) -> str:
    """Return sorted VLANs as '3600-3605,3610'."""
    out, vlans = [], sorted(set(vlans))
    idx = 0
    while idx < len(vlans):
        end = idx
        while end + 1 < len(vlans) and vlans[end + 1] == vlans[end] + 1:
            end += 1
        out.append(str(vlans[idx]) if end == idx else f"{vlans[idx]}-{vlans[end]}")
        idx = end + 1
    return ",".join(out)


def sitePrefix(state: SiteState) -> str:
    """Return the site URN prefix."""
    site = _dict(state.main.get(state.sitename))
    return f"{state.prefixSite}:{site.get('domain', '')}:{site.get('year', '')}"


def portUri(state: SiteState, node: str, port: str) -> str:
    """Return the model URI of a port."""
    return f"{sitePrefix(state)}:{node}:{replaceSpecialSymbols(port)}"


def switchNames(state: SiteState) -> list[str]:
    """Return the configured switches of the site."""
    names = _dict(state.main.get(state.sitename)).get("switch", [])
    return [str(name) for name in names] if isinstance(names, list) else []


def nodeType(state: SiteState, node: str) -> str | None:
    """Return 'switch', 'server' or None."""
    if node in _index(state)["switches"]:
        return "switch"
    return "server" if node in state.hosts else None


def _lagMembers(state: SiteState, switch: str) -> dict[str, list[str]]:
    """Return {lag port: [member ports]} for a switch."""
    out = {}
    for port, data in _dict(state.switchports.get(switch)).items():
        members = _dict(data).get("channel-member") or []
        if isinstance(members, list) and members:
            out[port] = [str(member) for member in members]
    return out


def _buildPorts(state: SiteState) -> dict[str, list[str]]:
    """Compute {node: [terminal ports]}; ports whose model name is not URI safe are skipped (names are untrusted device and agent data)."""
    out = {}
    for switch in switchNames(state):
        members = {portKey(member) for lst in _lagMembers(state, switch).values() for member in lst}
        ports = [port for port in _dict(state.switchports.get(switch)) if not str(port).lower().startswith("vlan") and portKey(port) not in members]
        out[switch] = sorted(ports, key=_natural)
    for host, data in state.hosts.items():
        if host in out:
            continue
        intfs = _dict(_dict(_dict(_dict(data).get("hostinfo")).get("NetInfo")).get("interfaces"))
        out[host] = sorted(intfs, key=_natural)
    return {node: [port for port in ports if PORT_NAME_RE.fullmatch(replaceSpecialSymbols(str(port)))] for node, ports in out.items()}


def _index(state: SiteState) -> dict:
    """Return the per-SiteState indexes, built once: terminal ports, portKey -> name per node, uri -> (node, port), switch set."""
    idx = state.cache.get("index")
    if idx is None:
        ports = _buildPorts(state)
        names = {node: {} for node in ports}
        uris = {}
        for node, lst in ports.items():
            for port in lst:
                names[node].setdefault(portKey(port), port)
                uris.setdefault(portUri(state, node, port), (node, port))
        idx = state.cache["index"] = {"ports": ports, "names": names, "uris": uris, "switches": frozenset(switchNames(state))}
    return idx


def terminalPorts(state: SiteState) -> dict[str, list[str]]:
    """Return {node: [terminal ports]}: switch ports minus Vlan interfaces and LAG members, host interfaces."""
    return _index(state)["ports"]


def findPort(state: SiteState, node: str, port: str) -> str | None:
    """Return the termination point name matching port (by portKey) on node, or None."""
    return _index(state)["names"].get(node, {}).get(portKey(port))


def findUri(state: SiteState, uri: str) -> tuple[str, str] | None:
    """Return (node, port) whose URI equals uri, or None."""
    return _index(state)["uris"].get(uri)


def _hostIntf(state: SiteState, node: str, port: str) -> dict:
    """Return the agent-reported interface dict of a host port."""
    return _dict(_dict(_dict(_dict(state.hosts.get(node)).get("hostinfo")).get("NetInfo")).get("interfaces")).get(port) or {}


def _confPort(state: SiteState, switch: str, port: str) -> dict:
    """Return the switch port config matching port raw or sanitized."""
    key = portKey(port)
    for name, conf in _dict(_dict(state.main.get(switch)).get("ports")).items():
        if portKey(name) == key:
            return _dict(conf)
    return {}


def vlanSet(state: SiteState, node: str, port: str) -> frozenset:
    """Return the VLANs configured for a port (cached). An empty range allows nothing here; ConflictChecker skips its check on an empty
    range, so the resolver is stricter than the checker on purpose.
    """
    cache = state.cache.setdefault("vlans", {})
    key = (node, port)
    if key not in cache:
        if nodeType(state, node) == "server":
            raw = _dict(_hostIntf(state, node, port)).get("vlan_range_list", [])
        else:
            conf = _confPort(state, node, port)
            raw = conf["vlan_range_list"] if "vlan_range_list" in conf else _dict(state.main.get(node)).get("vlan_range_list", [])
        # Ports with the same configured range share one frozenset object, so later comparisons and memo lookups are identity hits.
        parsed = state.cache.setdefault("parsed", {})
        text = repr(raw)
        if text not in parsed:
            parsed[text] = frozenset(parseVlans(raw))
        cache[key] = parsed[text]
    return cache[key]


def vlanRange(state: SiteState, node: str, port: str) -> list[int]:
    """Return the sorted VLANs configured for a port."""
    return sorted(vlanSet(state, node, port))


def ipPools(state: SiteState, node: str, port: str) -> list[str]:
    """Return sorted IP pools (CIDR strings) allowed on a port."""
    if nodeType(state, node) == "server":
        src = [_dict(_hostIntf(state, node, port))]
    else:
        src = [_dict(state.main.get(node)), _dict(state.main.get(state.sitename))]
    out = set()
    for key in ("ipv4-address-pool-list", "ipv6-address-pool-list"):
        values = next((_dict(item)[key] for item in src if key in item), [])
        for val in values.split(",") if isinstance(values, str) else values or []:
            try:
                net = ipaddress.ip_network(str(val).strip(), strict=False)
            except ValueError:
                continue
            if net.version == 6 and net.prefixlen > IPV6_MAX_PREFIXLEN:
                continue
            out.add(str(net))
    return sorted(out)


def capacity(state: SiteState, node: str, port: str) -> int | None:
    """Return port capacity in Mbit/s or None when unknown."""
    if nodeType(state, node) == "server":
        val = _toInt(_dict(_dict(_hostIntf(state, node, port)).get("bwParams")).get("maximumCapacity"))
    else:
        val = _toInt(_dict(_dict(state.switchports.get(node)).get(port)).get("bandwidth"))
    return val if val and val > 0 else None


def qosEnforced(state: SiteState, node: str, port: str) -> bool:
    """Mirror QualityOfService.checkQoSEnabled for a switch port, or the agent noqos flag for a host."""
    if nodeType(state, node) == "server":
        return not _dict(_dict(_dict(_dict(_dict(state.hosts.get(node)).get("hostinfo")).get("Summary")).get("config")).get("agent")).get("noqos")
    swlimit = _dict(state.main.get(node)).get("rate_limit", "")
    if swlimit != "" and not bool(swlimit):
        return False
    conf = _confPort(state, node, port)
    return True if "rate_limit" not in conf else bool(conf["rate_limit"])


def minGranularity(state: SiteState, node: str, port: str) -> tuple[int, int]:
    """Return (minimum capacity, granularity) in Mbit/s."""
    if nodeType(state, node) == "server":
        bwp = _dict(_dict(_hostIntf(state, node, port)).get("bwParams"))
        return _toInt(bwp.get("minimumCapacity"), 100), _toInt(bwp.get("granularity"), 100) or 100
    return SWITCH_GRANULARITY, SWITCH_GRANULARITY


def maxPolicyRate(state: SiteState, node: str) -> int:
    """Return the switch max_policy_rate."""
    return _toInt(_dict(_dict(state.main.get(node)).get("qos_policy")).get("max_policy_rate"), DEFAULT_MAX_POLICY_RATE)


def defaultCapacity(state: SiteState) -> int:
    """Return the Mbit/s charged to bestEffort connections; converts default_params.bw.unit like BWService.convertForBWService."""
    bw = _dict(_dict(_dict(state.main.get(state.sitename)).get("default_params")).get("bw"))
    val, unit = _toInt(bw.get("minCapacity"), 100), bw.get("unit", "mbps")
    if unit == "mbps":
        return val
    if unit == "gbps":
        return val * 1000
    if unit == "bps":
        return val // 1000000
    if unit == "kbps":
        return val // 1000
    return 100


def connections(state: SiteState) -> Iterator[tuple[str, dict]]:
    """Yield (connection id, entry) over vsw, singleport and kube."""
    for key in CONN_KEYS:
        for connid, entry in _dict(state.active.get(key)).items():
            if isinstance(entry, dict):
                yield str(connid), entry


def connWindow(entry: dict) -> tuple[int, int]:
    """Return (start, end) epoch seconds of a connection; missing start is 0 and missing end is 2147483647."""
    exists = _dict(_dict(entry.get("_params")).get("existsDuring"))
    return _toInt(exists.get("start"), 0), _toInt(exists.get("end"), NO_END)


def _overlaps(entry: dict, start: int, end: int) -> bool:
    """Return True when the connection shares more than 0 seconds with start..end."""
    cstart, cend = connWindow(entry)
    return min(cend, end) - max(cstart, start) > 0


def _nodePorts(entry: dict, node: str) -> Iterator[tuple[str, dict]]:
    """Yield (port, port data) of a node inside a connection entry."""
    for port, data in _dict(entry.get(node)).items():
        if port != "_params" and isinstance(data, dict):
            yield str(port), data


def _systemVlans(state: SiteState, node: str) -> set:
    """Return VLANs held on node outside SiteRM (usedVLANs.system)."""
    vals = _dict(_dict(state.active.get("usedVLANs")).get("system")).get(node, [])
    return {int(val) for val in vals if _toInt(val)} if isinstance(vals, list) else set()


def usedVlans(state: SiteState, node: str, start: int, end: int) -> set:
    """Return VLANs in use on any port of node during start..end."""
    out = _systemVlans(state, node)
    for _connid, entry in connections(state):
        if not _overlaps(entry, start, end):
            continue
        for _port, data in _nodePorts(entry, node):
            val = _toInt(_dict(data.get("hasLabel")).get("value"))
            if val:
                out.add(val)
    return out


def vlanHolder(state: SiteState, node: str, vlan: int, start: int, end: int) -> str | None:
    """Return the termination point of node that holds vlan during start..end, '(system)' for a usedVLANs.system hit, or None."""
    for _connid, entry in connections(state):
        if not _overlaps(entry, start, end):
            continue
        for port, data in _nodePorts(entry, node):
            if _toInt(_dict(data.get("hasLabel")).get("value")) == vlan:
                return findPort(state, node, port) or port
    return "(system)" if vlan in _systemVlans(state, node) else None


def usedBandwidth(state: SiteState, node: str, port: str, start: int, end: int) -> int:
    """Return Mbit/s reserved on a port by connections overlapping start..end."""
    total, name = 0, replaceSpecialSymbols(port)
    for _connid, entry in connections(state):
        if not _overlaps(entry, start, end):
            continue
        for cport, data in _nodePorts(entry, node):
            svc = _dict(data.get("hasService"))
            if replaceSpecialSymbols(cport) != name or svc.get("type") not in BW_CLASSES:
                continue
            try:
                total += BWService.convertToRate(svc)[0]
            except Exception:  # noqa: BLE001, S112  pylint: disable=broad-exception-caught
                continue  # malformed reservation data must not break the export
    return total


def ipEntries(state: SiteState, start: int, end: int) -> Iterator[tuple[str, Any, str]]:
    """Yield (host, ip_interface, owner) for addresses in use during start..end; owner is a connection id or 'system'. Delta addresses are already in the windowed connections."""

    def _parse(val):
        """Return val as an ip_interface, or None if it is not an address."""
        try:
            return ipaddress.ip_interface(str(val))
        except ValueError:
            return None

    for connid, entry in connections(state):
        if not _overlaps(entry, start, end):
            continue
        for host in [key for key in entry if key != "_params"]:
            for _port, data in _nodePorts(entry, host):
                for key in ("ipv4-address", "ipv6-address"):
                    iface = _parse(_dict(_dict(data.get("hasNetworkAddress")).get(key)).get("value"))
                    if iface:
                        yield host, iface, connid
    for host, byType in _dict(_dict(state.active.get("usedIPs")).get("system")).items():
        for vals in _dict(byType).values():
            for val in vals if isinstance(vals, list) else []:
                iface = _parse(val)
                if iface:
                    yield host, iface, "system"


def _allLinks(state: SiteState) -> dict[tuple, dict]:
    """Return deduplicated links between termination points, with a down flag (cached)."""
    if "alllinks" in state.cache:
        return state.cache["alllinks"]
    nodes = terminalPorts(state)
    found = {}
    for name, entry in _dict(state.topology).items():
        entry = _dict(entry)
        if _dict(entry.get("DeviceInfo")).get("type") not in ("switch", "server") or name not in nodes:
            continue
        for key, val in _dict(entry.get("topo")).items():
            val = _dict(val)
            peer, rport = val.get("device"), val.get("remoteportchannel") or val.get("port")
            if peer not in nodes or not isinstance(rport, str):
                continue
            lport = findPort(state, name, val.get("portchannel") or key)
            rport = findPort(state, peer, rport)
            if not lport or not rport or (name, lport) == (peer, rport):
                continue
            ends = tuple(sorted([(name, lport), (peer, rport)]))
            link = found.setdefault(ends, {"id": f"{ends[0][0]},{ends[0][1]},{ends[1][0]},{ends[1][1]}", "a": ends[0], "b": ends[1], "down": False})
            link["down"] = link["down"] or val.get("down") is True
    state.cache["alllinks"] = found
    return found


def links(state: SiteState) -> list[dict]:
    """Return usable (not down) links sorted by id: {id, a: (node, port), b: (node, port)} (cached)."""
    if "links" not in state.cache:
        state.cache["links"] = sorted((link for link in _allLinks(state).values() if not link["down"]), key=lambda link: link["id"])
    return state.cache["links"]


def withoutConnection(state: SiteState, connuuid: str) -> SiteState:
    """Return a copy of state whose active config has no connection of the given path builder id."""
    token = f"conn+local+{connuuid}"
    active = dict(state.active)
    for key in CONN_KEYS:
        if isinstance(active.get(key), dict):
            active[key] = {connid: entry for connid, entry in active[key].items() if token not in str(connid)}
    return replace(state, active=active, cache={})


def noVswSwitches(state: SiteState) -> list[str]:
    """Return configured switches that cannot carry a connection: main[sw] is not a dict or its vsw is not the switch name."""
    return [sw for sw in switchNames(state) if _dict(state.main.get(sw)).get("vsw") != sw]


def usableRange(net) -> tuple[int, int] | None:
    """Return (first, last) usable address numbers of a pool, or None when empty. Skips the network address, the first host (gateway) and, for IPv4, broadcast."""
    first = int(net.network_address) + 2
    last = int(net.broadcast_address) - (1 if net.version == 4 else 0)
    return (first, last) if first <= last else None


def _freeIpCount(pool: str, used: set) -> int:
    """Return how many usable addresses of pool are not in used."""
    net = ipaddress.ip_network(pool)
    first, last = usableRange(net) or (1, 0)
    total = min(max(last - first + 1, 0), MAX_IPV6_COUNT)
    return max(total - sum(1 for ip in used if ip in net and first <= int(ip) <= last), 0)


def networkExport(state: SiteState) -> dict[str, Any]:
    """Return the site as an RFC 8345 / RFC 7951 network document."""
    now = state.now
    allLinks = _allLinks(state)
    linkState = {}
    for link in allLinks.values():
        for end in (link["a"], link["b"]):
            if linkState.get(end) != "down":
                linkState[end] = "down" if link["down"] else "up"
    usedAddrs = {iface.ip for _host, iface, _owner in ipEntries(state, now, now + 1)}
    compact, freeCounts = {}, {}

    def _compact(vlans, used=None):
        """Memoize compactVlans of vlans minus used within one node: ports share VLAN set objects, so the key is object identity."""
        key = (id(vlans), used is not None)
        if key not in compact:
            compact[key] = compactVlans(vlans if used is None else vlans - used)
        return compact[key]

    def _free(pool):
        """Memoize the free address count of a pool."""
        if pool not in freeCounts:
            freeCounts[pool] = _freeIpCount(pool, usedAddrs)
        return freeCounts[pool]

    nodes = []
    for node, ports in sorted(terminalPorts(state).items()):
        lags = _lagMembers(state, node) if nodeType(state, node) == "switch" else {}
        used = frozenset(usedVlans(state, node, now, now + 1))
        compact.clear()
        tps = []
        for port in ports:
            vlans = vlanSet(state, node, port)
            cap = capacity(state, node, port)
            reserved = usedBandwidth(state, node, port, now, now + 1)
            tp = {
                "tp-id": port,
                "siterm:uri": portUri(state, node, port),
                "siterm:vlan-range": _compact(vlans),
                "siterm:free-vlans": _compact(vlans, used),
                "siterm:ip-pools": [{"prefix": pool, "free": _free(pool)} for pool in ipPools(state, node, port)],
                "siterm:bandwidth": {"capacity": cap, "reserved": reserved, "available": None if cap is None else max(cap - reserved, 0)},
                "siterm:qos-enforced": qosEnforced(state, node, port),
                "siterm:link-state": linkState.get((node, port), "unknown"),
            }
            if port in lags:
                tp["siterm:members"] = sorted(lags[port], key=_natural)
            tps.append(tp)
        nodes.append({"node-id": node, "siterm:type": nodeType(state, node), "ietf-network-topology:termination-point": tps})
    outLinks = [
        {"link-id": link["id"], "source": {"source-node": link["a"][0], "source-tp": link["a"][1]}, "destination": {"dest-node": link["b"][0], "dest-tp": link["b"][1]}}
        for link in sorted(allLinks.values(), key=lambda link: link["id"])
        if not link["down"]
    ]
    return {"ietf-network:networks": {"network": [{"network-id": state.sitename, "network-types": {"ietf-l2-topology:l2-network": {}}, "node": nodes, "ietf-network-topology:link": outLinks}]}}
