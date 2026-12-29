#!/usr/bin/env python3
# pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
"""Host QoS intents: place IP ranges on host NICs, split bandwidth per NIC and resolve requests."""

import ipaddress
from dataclasses import replace
from typing import Any

from SiteFE.Intents.network import (
    NO_END,
    SiteState,
    _dict,
    capacity,
    connWindow,
    ipEntries,
    minGranularity,
    nodeType,
    qosEnforced,
    usedBandwidth,
)
from SiteFE.Intents.resolver import _err, _rfc3339, _schedule
from SiteRMLibs.BWService import BWService
from SiteRMLibs.DefaultParams import SERVICE_DOWN_TIMEOUT

# activeDeltas output["hostqos"][<class uri>] = {"_params": {...}, <scope>: {ITEM: {...}}}; scope is SITE_SCOPE or a hostname.
SITE_SCOPE = "site"
ITEM = "qos"


def hostsState(hosts: dict, active: dict, now: int) -> SiteState:
    """Return a SiteState with only hosts and the active config: enough for placement, shares and host QoS checks."""
    return SiteState("", {}, {}, hosts, {}, active, now)


def _net(value) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """Return value as a network, or None when it is not one (all site inputs are untrusted)."""
    try:
        return ipaddress.ip_network(str(value).strip(), strict=False)
    except ValueError:
        return None


def _overlap(net, other) -> bool:
    """Return True when two networks of the same family overlap."""
    return net.version == other.version and net.overlaps(other)


def qosHosts(state: SiteState, scopeHost: str | None = None) -> list[str]:
    """Return live hosts that apply QoS, only scopeHost when given."""
    out = []
    for name, host in state.hosts.items():
        if scopeHost and name != scopeHost:
            continue
        try:
            fresh = int(_dict(host).get("updatedate") or 0) + SERVICE_DOWN_TIMEOUT >= state.now
        except (TypeError, ValueError):
            fresh = False
        if fresh and qosEnforced(state, name, ""):
            out.append(name)
    return sorted(out)


def _carried(state: SiteState, host: str) -> list[tuple[str, Any]]:
    """Return (interface, network) pairs a host carries: its NIC addresses (as /32 or /128) and qos.interfaces ranges by master interface (cached)."""
    cache = state.cache.setdefault("hostqosCarried", {})
    if host not in cache:
        info = _dict(_dict(state.hosts.get(host)).get("hostinfo"))
        out = []
        for intf, data in _dict(_dict(info.get("NetInfo")).get("interfaces")).items():
            for family, key in (("10", "ipv6-address"), ("2", "ipv4-address")):
                items = _dict(data).get(family)
                for item in items if isinstance(items, list) else []:
                    try:
                        out.append((intf, ipaddress.ip_network(ipaddress.ip_interface(str(_dict(item).get(key))).ip)))
                    except ValueError:
                        continue
        qosIntfs = _dict(_dict(_dict(_dict(info.get("Summary")).get("config")).get("qos")).get("interfaces"))
        for params in qosIntfs.values():
            master = _dict(params).get("master_intf")
            for key in ("ipv6_range", "ipv4_range"):
                ranges = _dict(params).get(key)
                for val in ranges if isinstance(ranges, list) else [ranges]:
                    if master and val and (net := _net(val)):
                        out.append((master, net))
        cache[host] = out
    return cache[host]


def placePrefix(state: SiteState, hosts: list[str], prefix: str) -> list[tuple[str, str]]:
    """Return sorted (host, interface) pairs among hosts whose NIC carries prefix and has a known capacity."""
    net = _net(prefix)
    if net is None:
        return []
    found = set()
    for host in hosts:
        for intf, carried in _carried(state, host):
            if _overlap(net, carried) and capacity(state, host, intf):
                found.add((host, intf))
    return sorted(found)


def classShares(state: SiteState, cls: dict, scopeHost: str | None) -> dict[tuple[str, str], dict]:
    """Split a class over the NICs that carry its prefixes, by NIC capacity: {(host, intf): {commit, max, prefixes}} in Mbit/s."""
    hosts = qosHosts(state, scopeHost)
    placed = {}
    for prefix in cls["prefixes"]:
        for nic in placePrefix(state, hosts, prefix):
            placed.setdefault(nic, []).append(prefix)
    total = sum(capacity(state, *nic) for nic in placed)
    out = {}
    for nic, prefixes in placed.items():
        cap = capacity(state, *nic)
        low, gran = minGranularity(state, *nic)
        commit = max(low, int(cls["commit_mbps"] * cap / total) // gran * gran)
        top = min(cap, max(commit, int(cls["max_mbps"] * cap / total) // gran * gran))
        out[nic] = {"commit": commit, "max": top, "prefixes": prefixes}
    return out


def _rate(svc: dict, key: str) -> int:
    """Return a BandwidthService value in Mbit/s, 0 when it is missing or malformed."""
    try:
        return int(BWService.convertToRate({"reservableCapacity": int(svc.get(key, 0)), "unit": svc.get("unit", "mbps")})[0])
    except Exception:  # noqa: BLE001  pylint: disable=broad-exception-caught
        return 0  # malformed reservation data must not break the resolver


def _prefixes(item: dict) -> list[str]:
    """Return the valid prefixes of a parsed class from its hasNetworkAddress *-prefix-list values."""
    out = []
    for key, addr in _dict(item.get("hasNetworkAddress")).items():
        values = _dict(addr).get("value")
        if str(key).endswith("-prefix-list"):
            out.extend(str(val) for val in (values if isinstance(values, list) else [values]) if _net(val))
    return out


def activeClasses(state: SiteState, start: int, end: int, skip: str | None = None) -> list[dict]:
    """Return active host QoS classes overlapping start..end as {uri, name, scope, prefixes, commit_mbps, max_mbps, start, end}; skip drops URIs containing it."""
    out = []
    for uri, entry in _dict(state.active.get("hostqos")).items():
        if skip and skip in str(uri):
            continue
        for scope, items in _dict(entry).items():
            item = _dict(_dict(items).get(ITEM))
            if scope == "_params" or not item:
                continue
            lo, hi = connWindow(item if _dict(item.get("_params")).get("existsDuring") else _dict(entry))
            if lo >= end or hi <= start:
                continue
            svc = _dict(item.get("hasService"))
            commit = _rate(svc, "reservableCapacity")
            out.append(
                {
                    "uri": str(uri),
                    "name": str(item.get("name") or str(uri).rsplit("+", 1)[-1]),
                    "scope": scope,
                    "prefixes": _prefixes(item),
                    "commit_mbps": commit,
                    "max_mbps": max(commit, _rate(svc, "maximumCapacity")),
                    "start": lo,
                    "end": hi,
                }
            )
    return out


def nicShares(state: SiteState, classes: list[dict]) -> dict[tuple[str, str], int]:
    """Return committed Mbit/s per (host, intf) of active classes (from activeClasses)."""
    out = {}
    for cls in classes:
        for nic, share in classShares(state, cls, None if cls["scope"] == SITE_SCOPE else cls["scope"]).items():
            out[nic] = out.get(nic, 0) + share["commit"]
    return out


def hostShares(state: SiteState, hostname: str) -> list[dict]:
    """Return the started classes that land on hostname's NICs: [{uri, name, intf, commit, max, prefixes, state}], rates in Mbit/s, state as last reported."""
    out = []
    for cls in activeClasses(state, state.now, state.now + 1):
        if cls["scope"] not in (SITE_SCOPE, hostname):
            continue
        params = _dict(_dict(_dict(_dict(state.active["hostqos"][cls["uri"]]).get(cls["scope"])).get(ITEM)).get("_params"))
        reported = _dict(_dict(params.get("hoststates")).get(hostname))
        for (host, intf), share in sorted(classShares(state, cls, None if cls["scope"] == SITE_SCOPE else cls["scope"]).items()):
            if host == hostname:
                out.append({"uri": cls["uri"], "name": cls["name"], "intf": intf, **share, "state": reported.get(intf, "")})
    return out


def _checkHost(state: SiteState, host: str | None) -> None:
    """Raise when a host scope names an unknown, silent or QoS-disabled host."""
    if host is None:
        return
    if nodeType(state, host) != "server":
        raise _err(422, "unknown-host", "Unknown host", "/host", f"Host {host} is not known to the site")
    if not qosEnforced(state, host, ""):
        raise _err(422, "qos-disabled", "QoS disabled", "/host", f"Host {host} does not apply QoS (agent.noqos is set)")
    if not qosHosts(state, host):
        raise _err(422, "host-unavailable", "Host unavailable", "/host", f"Host {host} did not report in the last {SERVICE_DOWN_TIMEOUT} seconds")


def _checkPrefix(state: SiteState, intent: dict, existing: list[dict], window: tuple[int, int], pointer: str, prefix: str) -> None:
    """Raise when a prefix lands nowhere, overlaps an active class in an overlapping scope, or contains an address a connection assigned."""
    host, net = intent["host"], _net(prefix)
    where = f" on {host}" if host else ""
    if not placePrefix(state, qosHosts(state, host), prefix):
        raise _err(422, "range-not-found", "Range not found", pointer, f"No live host with QoS enabled carries {prefix}{where}")
    for cls in existing:
        if host and cls["scope"] not in (SITE_SCOPE, host):
            continue
        for other in cls["prefixes"]:
            if _overlap(net, _net(other)):
                raise _err(409, "prefix-in-use", "Prefix in use", pointer, f"{prefix} overlaps {other} of {cls['uri']}")
    for node, iface, owner in ipEntries(state, *window):
        if owner != "system" and (not host or node == host) and iface.version == net.version and iface.ip in net:
            raise _err(409, "address-in-use", "Address in use", pointer, f"{prefix} contains {iface.ip} assigned to {owner} on {node}")


def resolveHostQoS(state: SiteState, intent: dict, skip: str | None = None) -> dict:
    """Resolve a host QoS intent dict into a dry-run document or raise IntentError; skip drops own classes on a schedule change."""
    start, end = _schedule(intent, state.now)
    _checkHost(state, intent["host"])
    existing = activeClasses(state, start, end, skip)
    used = nicShares(state, existing)
    asked, classesOut = {}, []
    for idx, cls in enumerate(intent["classes"]):
        for pidx, prefix in enumerate(cls["prefixes"]):
            _checkPrefix(state, intent, existing, (start, end), f"/classes/{idx}/prefixes/{pidx}", prefix)
        shares = classShares(state, cls, intent["host"])
        for nic, share in shares.items():
            asked[nic] = asked.get(nic, 0) + share["commit"]
        placement = [{"node": host, "port": intf, **share} for (host, intf), share in sorted(shares.items())]
        classesOut.append({"name": cls["name"], "prefixes": cls["prefixes"], "commit": cls["commit_mbps"], "max": cls["max_mbps"], "unit": "mbps", "placement": placement})
    for (host, intf), need in sorted(asked.items()):
        cap, vlan, hq = capacity(state, host, intf), usedBandwidth(state, host, intf, start, end), used.get((host, intf), 0)
        if need + vlan + hq > cap:
            available = max(cap - vlan - hq, 0)
            raise _err(
                409,
                "insufficient-bandwidth",
                "Insufficient bandwidth",
                "/classes",
                f"Insufficient bandwidth on {host} {intf}: {available} Mbit/s available (capacity {cap}, VLAN {vlan}, host QoS {hq}), {need} Mbit/s requested",
                {"bottleneck": {"node": host, "port": intf, "available": available}},
            )
    return {
        "kind": "hostqos",
        "alias": intent.get("alias"),
        "host": intent["host"],
        "schedule": {"start": _rfc3339(start), "end": None if end == NO_END else _rfc3339(end)},
        "classes": classesOut,
        "_internal": {"start": start, "end": end, "classes": intent["classes"]},
    }


def withoutStates(value: Any) -> Any:
    """Return value without the runtime keys hoststates and networkstatus, recursively."""
    if isinstance(value, dict):
        return {key: withoutStates(val) for key, val in value.items() if key not in ("hoststates", "networkstatus")}
    return value


def checkActiveClass(state: SiteState, uri: str, entry: dict) -> None:
    """Raise IntentError when a parsed class (from a local or SENSE-O delta) does not fit next to state.active; checks it as the resolver checks an intent."""
    for cls in activeClasses(replace(state, active={"hostqos": {uri: entry}}), 0, NO_END):
        if not cls["prefixes"]:
            raise _err(422, "range-not-found", "Range not found", "/classes/0/prefixes", f"{uri} has no IP prefixes")
        intent = {"host": None if cls["scope"] == SITE_SCOPE else cls["scope"], "schedule": {"start": cls["start"], "end": cls["end"]}, "classes": [cls]}
        resolveHostQoS(state, intent, skip=uri)


def pinnedHostQoS(resolved: dict, start: int, end: int) -> dict:
    """Return a resolver input that repeats a resolved host QoS intent in a new window."""
    return {"kind": "hostqos", "alias": resolved.get("alias"), "host": resolved["host"], "schedule": {"start": int(start), "end": int(end)}, "classes": resolved["_internal"]["classes"]}
