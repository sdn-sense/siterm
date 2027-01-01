#!/usr/bin/env python3
# pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
"""Host QoS intents: resolve requests, check parsed classes and list a host's classes; placement and shares live in network."""

from dataclasses import replace
from typing import Any

from SiteFE.Intents.network import (
    ITEM,
    NO_END,
    SITE_SCOPE,
    SiteState,
    _dict,
    _net,
    _overlap,
    activeClasses,
    capacity,
    classShares,
    hostQoSUsed,
    ipEntries,
    minGranularity,
    nodeType,
    placePrefix,
    prefixMatches,
    qosEnforced,
    qosHosts,
    usedBandwidth,
)
from SiteFE.Intents.resolver import _err, _rfc3339, _schedule
from SiteRMLibs.DefaultParams import SERVICE_DOWN_TIMEOUT


def hostShares(state: SiteState, hostname: str) -> list[dict]:
    """Return the started classes that land on hostname's NICs: [{uri, name, intf, commit, max, prefixes, state}], rates in Mbit/s, state as last reported."""
    out = []
    for cls in activeClasses(state, state.now, state.now + 1):
        if cls["scope"] not in (SITE_SCOPE, hostname):
            continue
        params = _dict(_dict(_dict(_dict(state.active["hostqos"][cls["uri"]]).get(cls["scope"])).get(ITEM)).get("_params"))
        reported = _dict(_dict(params.get("hoststates")).get(hostname))
        for (host, intf), share in sorted(classShares(state, cls, None if cls["scope"] == SITE_SCOPE else cls["scope"]).items()):
            if host != hostname:
                continue
            byDevice = {}
            for prefix in share["prefixes"]:
                for device, match in prefixMatches(state, host, intf, prefix):
                    byDevice.setdefault(device, set()).add(match)
            # One class leaving through several devices of one NIC: each device gets an even part of the NIC share.
            parts = len(byDevice)
            for device, prefixes in sorted(byDevice.items()):
                out.append(
                    {
                        "uri": cls["uri"],
                        "name": cls["name"],
                        "intf": intf,
                        "device": device,
                        "commit": max(share["commit"] // parts, 1),
                        "max": max(share["max"] // parts, 1),
                        "prefixes": sorted(prefixes),
                        "state": reported.get(intf, ""),
                    }
                )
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


def _checkShareMax(state: SiteState, cls: dict, shares: dict, pointer: str) -> None:
    """Raise when the NIC minimum and granularity push the summed share max above the booked max."""
    total = sum(share["max"] for share in shares.values())
    if total <= cls["max_mbps"]:
        return
    minimums = ", ".join(f"{host} {intf} {max(minGranularity(state, host, intf)[0], 1)} Mbit/s" for host, intf in sorted(shares))
    detail = f"Class {cls['name']} max {cls['max_mbps']} Mbit/s is below what its NICs can shape ({total} Mbit/s in total); each NIC takes at least its minimum: {minimums}"
    raise _err(422, "share-below-minimum", "Share below minimum", pointer, detail)


def resolveHostQoS(state: SiteState, intent: dict) -> dict:
    """Resolve a host QoS intent dict against state.active into a dry-run document or raise IntentError; drop the intent's own classes first on a change (withoutConnection)."""
    start, end = _schedule(intent, state.now)
    _checkHost(state, intent["host"])
    existing = activeClasses(state, start, end)
    asked, classesOut = {}, []
    for idx, cls in enumerate(intent["classes"]):
        for pidx, prefix in enumerate(cls["prefixes"]):
            _checkPrefix(state, intent, existing, (start, end), f"/classes/{idx}/prefixes/{pidx}", prefix)
        shares = classShares(state, cls, intent["host"])
        _checkShareMax(state, cls, shares, f"/classes/{idx}/max")
        for nic, share in shares.items():
            asked[nic] = asked.get(nic, 0) + share["commit"]
        placement = [
            {"node": host, "port": intf, **share, "prefixes": sorted({match for prefix in share["prefixes"] for _, match in prefixMatches(state, host, intf, prefix)})}
            for (host, intf), share in sorted(shares.items())
        ]
        classesOut.append({"name": cls["name"], "prefixes": cls["prefixes"], "commit": cls["commit_mbps"], "max": cls["max_mbps"], "unit": "mbps", "placement": placement})
    for (host, intf), need in sorted(asked.items()):
        cap, used = capacity(state, host, intf), usedBandwidth(state, host, intf, start, end)
        if need + used > cap:
            hq = hostQoSUsed(state, start, end).get((host, intf), 0)
            available = max(cap - used, 0)
            raise _err(
                409,
                "insufficient-bandwidth",
                "Insufficient bandwidth",
                "/classes",
                f"Insufficient bandwidth on {host} {intf}: {available} Mbit/s available (capacity {cap}, VLAN {used - hq}, host QoS {hq}), {need} Mbit/s requested",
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
    """Raise IntentError when a parsed class (from a local or SENSE-O delta) that is not in state.active does not fit next to it; checks it as the resolver checks an intent."""
    for cls in activeClasses(replace(state, active={"hostqos": {uri: entry}}, cache={}), 0, NO_END):
        if not cls["prefixes"]:
            raise _err(422, "range-not-found", "Range not found", "/classes/0/prefixes", f"{uri} has no IP prefixes")
        intent = {"host": None if cls["scope"] == SITE_SCOPE else cls["scope"], "schedule": {"start": cls["start"], "end": cls["end"]}, "classes": [cls]}
        resolveHostQoS(state, intent)


def pinnedHostQoS(resolved: dict, start: int, end: int) -> dict:
    """Return a resolver input that repeats a resolved host QoS intent in a new window."""
    return {"kind": "hostqos", "alias": resolved.get("alias"), "host": resolved["host"], "schedule": {"start": int(start), "end": int(end)}, "classes": resolved["_internal"]["classes"]}
