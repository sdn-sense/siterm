#!/usr/bin/env python3
"""Path builder resolver: path search, VLAN, IP and bandwidth admission, dry-run document."""

import ipaddress
from datetime import UTC, datetime

from SiteFE.Intents.delta import CONN_LAYOUT
from SiteFE.Intents.models import IntentError
from SiteFE.Intents.network import (
    NO_END,
    SiteState,
    _dict,
    capacity,
    compactVlans,
    defaultCapacity,
    findPort,
    findUri,
    ipEntries,
    ipPools,
    links,
    maxPolicyRate,
    minGranularity,
    nodeType,
    noVswSwitches,
    portUri,
    qosEnforced,
    usableRange,
    usedBandwidth,
    usedVlans,
    vlanHolder,
    vlanSet,
)
from SiteRMLibs.ArchifyTopology import portKey
from SiteRMLibs.DefaultParams import SERVICE_NOACCEPT_TIMEOUT

MAX_NODES = 12
MAX_PATHS = 200
MAX_STEPS = 200000
MAX_ALTERNATIVES = 3
MAX_IP_CANDIDATES = 65536
CONN = "/connections/0"


def _err(status: int, slug: str, title: str, pointer: str, detail: str, extra: dict | None = None) -> IntentError:  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Build an IntentError with one pointer entry."""
    return IntentError(status, slug, title, detail, [{"pointer": pointer, "detail": detail}], extra)


def _resolveEnd(state: SiteState, item: dict, pointer: str, nodeOnly: bool = False) -> tuple[str, str | None]:
    """Resolve a terminal or hop dict to (node, port); port is None for a node-only hop."""
    if item.get("uri"):
        found = findUri(state, str(item["uri"]))
        if not found:
            raise _err(422, "unknown-terminal", "Unknown port", pointer, "No port has the given uri")
        return found
    node, port = item.get("node"), item.get("port")
    if not node or nodeType(state, node) is None:
        raise _err(422, "unknown-terminal", "Unknown node", pointer, f"Unknown node {node}")
    if port is None and nodeOnly:
        return node, None
    real = findPort(state, node, port) if port else None
    if not real:
        raise _err(422, "unknown-terminal", "Unknown port", pointer, f"Unknown port {port} on {node}")
    return node, real


def _search(state: SiteState, termA: tuple[str, str], termB: tuple[str, str], skip: frozenset = frozenset()) -> list[list[tuple[tuple, tuple]]]:
    """Enumerate simple paths between two terminals as lists of (local end, remote end) links, shortest first; nodes in skip are not used."""
    if termA[0] in skip or termB[0] in skip:
        return []
    adj = {}
    for link in links(state):
        if link["a"][0] in skip or link["b"][0] in skip:
            continue
        adj.setdefault(link["a"][0], []).append((link["a"], link["b"]))
        adj.setdefault(link["b"][0], []).append((link["b"], link["a"]))
    terms = {termA, termB}
    termNodes = {termA[0]: termA, termB[0]: termB}
    found, steps, cut = [], [0], [False]

    def _allowed(local, remote):
        """Hosts are only endpoints and leave through their terminal port; switch terminal ports are never link ports."""
        for end in (local, remote):
            if nodeType(state, end[0]) == "server":
                if end[0] not in termNodes or end != termNodes[end[0]]:
                    return False
            elif end in terms:
                return False
        return True

    def _dfs(node, visited, used, limit):
        """Collect paths from node to termB that visit exactly limit nodes."""
        steps[0] += 1
        if len(found) >= MAX_PATHS or steps[0] > MAX_STEPS:
            return
        if node == termB[0]:
            if len(visited) == limit:
                found.append(list(used))
            return
        if len(visited) >= limit:
            cut[0] = True
            return
        for local, remote in adj.get(node, []):
            if remote[0] in visited or not _allowed(local, remote):
                continue
            used.append((local, remote))
            _dfs(remote[0], visited | {remote[0]}, used, limit)
            used.pop()

    if termA[0] == termB[0]:
        return [[]] if nodeType(state, termA[0]) == "switch" else []
    # Iterative deepening keeps the MAX_PATHS cut-off from dropping the shortest paths.
    for limit in range(2, MAX_NODES + 1):
        cut[0] = False
        _dfs(termA[0], {termA[0]}, [], limit)
        if not cut[0] or len(found) >= MAX_PATHS or steps[0] > MAX_STEPS:
            break
    return found


def _pathPorts(termA, termB, linkList) -> list[tuple[str, str]]:
    """Return ordered, de-duplicated (node, port) list for a path."""
    seq = [termA]
    for local, remote in linkList:
        seq += [local, remote]
    seq.append(termB)
    out = []
    for item in seq:
        if item not in out:
            out.append(item)
    return out


def _hopsMatch(hops: list[tuple[str, str | None]], ports: list[tuple[str, str]]) -> bool:
    """Check that the path visits the hops in order."""
    pos = 0
    for node, port in hops:
        while pos < len(ports) and not (ports[pos][0] == node and (port is None or portKey(ports[pos][1]) == portKey(port))):
            pos += 1
        if pos >= len(ports):
            return False
        pos += 1
    return True


class _Facts:
    """Per-request cache of port facts inside one admission window."""

    def __init__(self, state: SiteState, start: int, end: int):
        self.state, self.start, self.end = state, start, end
        self.ports, self.vlans, self.frees = {}, {}, {}

    def used(self, node: str) -> set:
        """Return VLANs in use on a node in the window."""
        if node not in self.vlans:
            self.vlans[node] = frozenset(usedVlans(self.state, node, self.start, self.end))
        return self.vlans[node]

    def free(self, node: str, port: str) -> frozenset:
        """Return the VLANs configured on a port that are not in use on its node in the window."""
        key = (node, port)
        if key not in self.frees:
            self.frees[key] = vlanSet(self.state, node, port) - self.used(node)
        return self.frees[key]

    def port(self, node: str, port: str) -> dict:
        """Return capacity, reservation and QoS facts of a port."""
        key = (node, port)
        if key not in self.ports:
            cap = capacity(self.state, node, port)
            used = usedBandwidth(self.state, node, port, self.start, self.end)
            minCap, gran = minGranularity(self.state, node, port)
            self.ports[key] = {
                "capacity": cap,
                "available": None if cap is None else max(cap - used, 0),
                "min": minCap,
                "gran": gran,
                "qos": qosEnforced(self.state, node, port),
            }
        return self.ports[key]

    def allowed(self, ports: list[tuple[str, str]], requested: set) -> set:
        """Return requested VLANs configured on every port of the path, ignoring use."""
        out = set(requested)
        for node, port in ports:
            out &= vlanSet(self.state, node, port)
        return out


def _evalPath(facts: _Facts, ports: list[tuple[str, str]], charge: int, requested: set) -> dict:
    """Evaluate bandwidth and VLAN availability of one candidate path."""
    avail, bottleneck = None, None
    for node, port in ports:
        val = facts.port(node, port)["available"]
        if val is not None and (avail is None or val < avail):
            avail, bottleneck = val, (node, port)
    free = set(requested)
    for sets in sorted((facts.free(node, port) for node, port in ports), key=len):
        free &= sets
        if not free:
            break
    return {"ports": ports, "available": avail, "bottleneck": bottleneck, "fits": avail is None or charge <= avail, "free": free}


def _checkCapacity(facts: _Facts, ports: list[tuple[str, str]], charge: int) -> None:
    """Raise invalid-capacity when charge breaks a port minimum or granularity."""
    for node, port in ports:
        info = facts.port(node, port)
        if charge < info["min"] or charge % info["gran"]:
            raise _err(
                422, "invalid-capacity", "Invalid capacity", f"{CONN}/bandwidth/capacity", f"{charge} Mbit/s is below the minimum {info['min']} or not a multiple of {info['gran']} on {node} {port}"
            )


def _vlanError(facts: _Facts, cand: dict, terms: list[dict], requested: set) -> IntentError:
    """Build the VLAN error for a candidate without a free VLAN."""
    single = next((idx for idx, term in enumerate(terms) if term["vlan"][0] == term["vlan"][1]), None)
    pointer = f"{CONN}/terminals/{single or 0}/vlan_tag"
    if not facts.allowed(cand["ports"], requested):
        return _err(422, "vlan-out-of-range", "VLAN out of range", f"{CONN}/terminals/0/vlan_tag", "No VLAN is allowed on every port of the path within the requested range")
    detail = "No free VLAN on the path"
    if single is not None:
        vlan = terms[single]["vlan"][0]
        hit = next(((node, vlanHolder(facts.state, node, vlan, facts.start, facts.end)) for node in dict.fromkeys(node for node, _port in cand["ports"]) if vlan in facts.used(node)), None)
        detail = f"VLAN {vlan} is in use on {hit[0]} {hit[1]}" if hit else f"VLAN {vlan} is not available on the path"
    return _err(409, "vlan-unavailable", "VLAN unavailable", pointer, detail)


def _bandwidthError(facts: _Facts, cands: list[dict]) -> IntentError:
    """Build insufficient-bandwidth for the candidate with the largest availability."""
    best = max(cands, key=lambda cand: -1 if cand["available"] is None else cand["available"])
    node, port = best["bottleneck"]
    gran = facts.port(node, port)["gran"]
    maxCap = (best["available"] // gran) * gran
    detail = f"Insufficient bandwidth on {node} {port}: {best['available']} Mbit/s available"
    return _err(
        409,
        "insufficient-bandwidth",
        "Insufficient bandwidth",
        f"{CONN}/bandwidth/capacity",
        detail,
        {"bottleneck": {"node": node, "port": port, "available": best["available"]}, "max_capacity": maxCap},
    )


def _policyLimit(facts: _Facts, cand: dict, charge: int) -> tuple[int, str] | None:
    """Return (lowest max_policy_rate, switch) over enforced switch ports of the path when charge exceeds it, else None."""
    hits = [(maxPolicyRate(facts.state, node), node) for node, port in cand["ports"] if nodeType(facts.state, node) == "switch" and facts.port(node, port)["qos"]]
    hits = [hit for hit in hits if charge > hit[0]]
    return min(hits) if hits else None


def _policyError(limit: tuple[int, str]) -> IntentError:
    """Build above-max-policy-rate for the lowest limit on the best candidate."""
    rate, switch = limit
    return _err(
        422,
        "above-max-policy-rate",
        "Above max policy rate",
        f"{CONN}/bandwidth/capacity",
        f"Requested capacity is above the {rate} Mbit/s max_policy_rate of {switch}",
        {"max_capacity": rate, "switch": switch},
    )


def _poolsFor(state: SiteState, ends: list[tuple[str, str]]) -> list[ipaddress._BaseNetwork]:  # pylint: disable=protected-access
    """Return pools common to all given ports, sorted."""
    common = None
    for node, port in ends:
        pools = set(ipPools(state, node, port))
        common = pools if common is None else common & pools
    return sorted((ipaddress.ip_network(pool) for pool in common or []), key=lambda net: (net.version, int(net.network_address), net.prefixlen))


def _pickPool(state: SiteState, wanted: str | None, explicit: list[str], ends: list[tuple[str, str]]):
    """Choose the pool for the connection's addresses."""
    pointer = f"{CONN}/ip_address_pool/prefix"
    common = _poolsFor(state, ends)
    if wanted:
        pool = ipaddress.ip_network(wanted)
        for node, port in ends:
            if not any(pool.version == net.version and pool.subnet_of(net) for net in map(ipaddress.ip_network, ipPools(state, node, port))):
                raise _err(422, "pool-not-allowed", "Pool not allowed", pointer, f"Pool {pool} is not allowed on {node} {port}")
        return pool
    for net in common:
        if all(ipaddress.ip_interface(addr).network.version == net.version and ipaddress.ip_interface(addr).network.subnet_of(net) for addr in explicit):
            return net
    if not common:
        raise _err(422, "no-pool", "No address pool", f"{CONN}/terminals", "No address pool is common to all terminal ports that need an address")
    raise _err(422, "pool-not-allowed", "Pool not allowed", f"{CONN}/terminals", "Requested address is outside the available pools")


def _freeAddress(pool, taken: set):
    """Return the next free usable address of the pool (see usableRange)."""
    span = usableRange(pool)
    if span:
        for count, num in enumerate(range(span[0], span[1] + 1)):
            if count >= MAX_IP_CANDIDATES:
                break
            addr = ipaddress.ip_address(num) if pool.version == 6 else ipaddress.IPv4Address(num)
            if addr not in taken:
                return addr
    raise _err(409, "pool-exhausted", "Address pool exhausted", f"{CONN}/ip_address_pool", f"No free address left in {pool}")


def _assignIps(state: SiteState, conn: dict, terms: list[tuple[str, str]], start: int, end: int) -> tuple[dict[int, str], str | None]:  # pylint: disable=too-many-locals
    """Return ({terminal index: 'addr/len'}, pool prefix) for terminals that asked for an address."""
    want = {idx: term["assign_ip"] for idx, term in enumerate(conn["terminals"]) if term.get("assign_ip")}
    if not want:
        return {}, None
    seen = set()
    for idx in sorted(want):
        if terms[idx][0] in seen:
            raise _err(
                409,
                "ip-unavailable",
                "IP unavailable",
                f"{CONN}/terminals/{idx}/assign_ip",
                f"{terms[idx][0]} already gets an address from this connection; ConflictChecker rejects overlapping addresses on one device",
            )
        seen.add(terms[idx][0])
    explicit = [val for val in want.values() if isinstance(val, str)]
    pool = _pickPool(state, conn.get("pool"), explicit, [terms[idx] for idx in want])
    entries = list(ipEntries(state, start, end))
    taken = {iface.ip for _host, iface, _owner in entries}
    out = {}
    for idx, val in sorted(want.items()):
        node = terms[idx][0]
        pointer = f"{CONN}/terminals/{idx}/assign_ip"
        iface = ipaddress.ip_interface(val) if isinstance(val, str) else None
        if iface and (iface.version != pool.version or not iface.network.subnet_of(pool)):
            raise _err(422, "pool-not-allowed", "Pool not allowed", pointer, f"{iface} is outside {pool}")
        net = iface.network if iface else pool
        for host, other, owner in entries:
            if host == node and other.network.version == net.version and other.network.overlaps(net):
                raise _err(409, "ip-unavailable", "IP unavailable", pointer, f"{node} already has {other} ({owner}) overlapping {net}")
        if iface:
            if iface.ip in taken:
                raise _err(409, "ip-unavailable", "IP unavailable", pointer, f"{iface.ip} is already in use")
            addr, plen = iface.ip, net.prefixlen
        else:
            addr, plen = _freeAddress(pool, taken), pool.prefixlen
        taken.add(addr)
        out[idx] = f"{addr}/{plen}"
    return out, str(pool)


def _warnings(facts: _Facts, cand: dict) -> list[str]:
    """Return advisory warnings for the chosen path."""
    out = []
    for node, port in cand["ports"]:
        if nodeType(facts.state, node) == "server":
            updated = _dict(facts.state.hosts.get(node)).get("updatedate")
            if not isinstance(updated, (int, float)) or updated < facts.state.now - SERVICE_NOACCEPT_TIMEOUT:
                out.append(f"Host {node} has not reported in the last {SERVICE_NOACCEPT_TIMEOUT // 60} minutes; ConflictChecker rejects the request until it does")
        info = facts.port(node, port)
        if not info["qos"]:
            out.append(f"QoS is not enforced on {node} {port}")
        if info["capacity"] is None:
            out.append(f"Capacity of {node} {port} is unknown; bandwidth is not checked there")
    return list(dict.fromkeys(out))


def _rfc3339(ts: int) -> str:
    """Format epoch seconds as RFC 3339 UTC."""
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _schedule(intent: dict, now: int) -> tuple[int, int]:
    """Return the validated (start, end) window."""
    sched = intent.get("schedule") or {}
    start, end = int(sched["start"]), int(sched.get("end", NO_END))
    if end <= start:
        raise _err(422, "invalid-schedule", "Invalid schedule", "/schedule/end", "end must be after start")
    if end <= now:  # ConflictChecker.checkEnd rejects an end in the past
        raise _err(422, "invalid-schedule", "Invalid schedule", "/schedule/end", "end must be in the future")
    return start, end


def _pathList(ports: list[tuple[str, str]]) -> list[dict[str, str]]:
    """Return ports in output form."""
    return [{"node": node, "port": port} for node, port in ports]


def _connection(intent: dict) -> dict:
    """Return the intent's only connection; it must have exactly two terminals."""
    conns = intent.get("connections") or []
    if len(conns) != 1:
        raise _err(422, "not-supported", "Not supported", "/connections", "Exactly one connection is supported")
    conn = conns[0]
    if len(conn.get("terminals") or []) != 2:
        raise _err(422, "not-supported", "Not supported", f"{CONN}/terminals", "Exactly two terminals are supported")
    return conn


def _ends(state: SiteState, conn: dict) -> tuple[list[tuple[str, str]], list[tuple[str, str | None]]]:
    """Return the resolved (terminals, hops) of a connection."""
    terms = [_resolveEnd(state, term, f"{CONN}/terminals/{idx}") for idx, term in enumerate(conn["terminals"])]
    if terms[0] == terms[1]:
        raise _err(422, "invalid-terminals", "Invalid terminals", f"{CONN}/terminals/1", "Both terminals are the same port")
    hops = [_resolveEnd(state, hop, f"{CONN}/hops/{idx}", True) for idx, hop in enumerate(conn.get("hops") or [])]
    return terms, hops


def _paths(state: SiteState, terms: list[tuple[str, str]], hops: list[tuple[str, str | None]]) -> list[tuple[list, list]]:
    """Return (ports, links) of each path between the terminals that visits the hops and crosses a switch."""
    skip = frozenset(noVswSwitches(state))
    paths = [(_pathPorts(terms[0], terms[1], lst), lst) for lst in _search(state, terms[0], terms[1], skip)]
    # A host-to-host direct link has no switch port and would give an empty delta.
    paths = [(ports, lst) for ports, lst in paths if _hopsMatch(hops, ports) and any(nodeType(state, node) == "switch" for node, _port in ports)]
    if not paths:
        detail = "No path connects the terminals through the given hops"
        if skip:
            detail += f"; {', '.join(sorted(skip))} cannot carry a connection: no vsw entry equal to the switch name"
        raise _err(422, "no-path", "No path", CONN, detail)
    return paths


def _candidates(facts: _Facts, paths: list[tuple[list, list]], conn: dict, charge: int, requested: set) -> list[dict]:
    """Evaluate each path; fitting first, then fewer links, then more available bandwidth."""
    cands = []
    for ports, linkList in paths:
        if conn["qos_class"] != "bestEffort":
            _checkCapacity(facts, ports, charge)
        cand = _evalPath(facts, ports, charge, requested)
        cand["links"] = linkList
        cands.append(cand)
    cands.sort(key=lambda cand: (not cand["fits"], len(cand["links"]), -(float("inf") if cand["available"] is None else cand["available"])))
    return cands


def _choose(facts: _Facts, cands: list[dict], conn: dict, charge: int, requested: set) -> dict:
    """Return the first candidate that fits, is under max_policy_rate and has a free VLAN; raise the error of the first check none passes."""
    fitting = [cand for cand in cands if cand["fits"]]
    if not fitting:
        raise _bandwidthError(facts, cands)
    if conn["qos_class"] != "bestEffort":
        limits = [_policyLimit(facts, cand, charge) for cand in fitting]
        if all(limits):
            raise _policyError(limits[0])
        fitting = [cand for cand, limit in zip(fitting, limits) if not limit]
    chosen = next((cand for cand in fitting if cand["free"]), None)
    if chosen is None:
        raise _vlanError(facts, next((cand for cand in fitting if facts.allowed(cand["ports"], requested)), fitting[0]), conn["terminals"], requested)
    return chosen


def resolveIntent(state: SiteState, intent: dict) -> dict:  # pylint: disable=too-many-locals
    """Resolve an intent dict into a dry-run document or raise IntentError."""
    conn = _connection(intent)
    start, end = _schedule(intent, state.now)
    terms, hops = _ends(state, conn)
    paths = _paths(state, terms, hops)
    facts = _Facts(state, start, end)
    charge = conn["capacity_mbps"] if conn["qos_class"] != "bestEffort" else defaultCapacity(state)
    reqLo, reqHi = max(t["vlan"][0] for t in conn["terminals"]), min(t["vlan"][1] for t in conn["terminals"])
    requested = set(range(reqLo, reqHi + 1))
    cands = _candidates(facts, paths, conn, charge, requested)
    chosen = _choose(facts, cands, conn, charge, requested)
    kept = [cand for cand in cands[:MAX_ALTERNATIVES] if cand is not chosen]
    vlan = min(chosen["free"])
    ips, pool = _assignIps(state, conn, terms, start, end)
    return _document(state, intent, conn, (start, end), chosen, kept, (vlan, charge, terms, (ips, pool)), facts)


def _document(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    state: SiteState,
    intent: dict,
    conn: dict,
    window: tuple[int, int],
    chosen: dict,
    kept: list[dict],
    picked: tuple,
    facts: _Facts,
) -> dict:
    """Assemble the dry-run document."""
    start, end = window
    vlan, charge, terms, (ips, pool) = picked
    termOut = [{"node": node, "port": port, **({"ip": ips[idx]} if idx in ips else {})} for idx, (node, port) in enumerate(terms)]
    ipByPort = {terms[idx]: ip for idx, ip in ips.items()}
    return {
        "alias": intent.get("alias"),
        "schedule": {"start": _rfc3339(start), "end": None if end == NO_END else _rfc3339(end)},
        "connections": [
            {
                "name": conn["name"],
                "vlan_tag": vlan,
                "bandwidth": {"qos_class": conn["qos_class"], "capacity": conn["capacity_mbps"], "unit": "mbps", "path_available": chosen["available"]},
                "path": _pathList(chosen["ports"]),
                "terminals": termOut,
                "alternatives": [{"path": _pathList(cand["ports"]), "free_vlans": compactVlans(cand["free"]), "path_available": cand["available"], "fits": cand["fits"]} for cand in kept],
                "warnings": _warnings(facts, chosen),
                "_internal": {
                    "start": start,
                    "end": end,
                    "charge": charge,
                    "pool": pool,
                    "vlanportLayout": CONN_LAYOUT,
                    "ports": [
                        {"node": node, "port": port, "uri": portUri(state, node, port), "role": "host" if nodeType(state, node) == "server" else "switch", "ip": ipByPort.get((node, port))}
                        for node, port in chosen["ports"]
                    ],
                    "links": [[{"node": loc[0], "port": loc[1]}, {"node": rem[0], "port": rem[1]}] for loc, rem in chosen["links"]],
                },
            }
        ],
    }


def pinnedIntent(resolved: dict, start: int, end: int) -> dict:
    """Return a resolver input that reproduces the resolved path, VLAN, addresses and bandwidth in a new window."""
    conn = resolved["connections"][0]
    internal = conn["_internal"]
    ends = [(term["node"], term["port"]) for term in conn["terminals"]]
    terms = [{"node": term["node"], "port": term["port"], "vlan": [conn["vlan_tag"]] * 2, "assign_ip": term.get("ip") or False} for term in conn["terminals"]]
    hops = [{"node": port["node"], "port": port["port"]} for port in internal["ports"] if (port["node"], port["port"]) not in ends]
    bandwidth = conn["bandwidth"]
    return {
        "alias": resolved.get("alias"),
        "schedule": {"start": int(start), "end": int(end)},
        "connections": [{"name": conn["name"], "qos_class": bandwidth["qos_class"], "capacity_mbps": bandwidth["capacity"], "pool": internal.get("pool"), "hops": hops, "terminals": terms}],
    }
