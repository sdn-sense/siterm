#!/usr/bin/env python3
# ruff: noqa: N999
"""
Build the site topology graph drawn by the web UI's React Flow viewer from SiteFE topology.json.

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2026/10/30
"""

import re
from collections import Counter

from SiteRMLibs.DefaultParams import SERVICE_DEAD_TIMEOUT

# "site" is a whole SiteRM site drawn as one node (multi-site views built outside SiteFE); a site's own topology.json never has one.
TIERS = ("cloud", "site", "switch", "server", "lan")
# Devices that exist only through a switch's configured ports: WAN peers (isAlias) and the per-switch LAN node (ports without a peer).
PORT_PEERS = ("cloud", "lan")
DOWN_LINK = "down"
# Service states by severity; anything else a service reports counts as UNKNOWN. FE services report as host "default".
STATES = ("OK", "UNKNOWN", "WARNING", "FAILED")
STATE_ALIASES = {"KEYBOARDINTERRUPT": "FAILED"}
FRONTEND_HOST = "default"
NO_EXCEPTION = "No Exception provided by service"


def _field(entry, key):
    """Return entry[key] if it is a dict, else an empty dict (topology.json and DB content are untrusted)."""
    value = entry.get(key) if isinstance(entry, dict) else None
    return value if isinstance(value, dict) else {}


def _int(value):
    """Return a non-negative int from untrusted data (0 when missing or malformed)."""
    try:
        return max(int(float(value)), 0)
    except (TypeError, ValueError):
        return 0


def portKey(port):
    """Canonical port name: Ethernet 1/1/13, ethernet1/1/13 and the model's Ethernet_1-1-13 all match.

    Model names (replaceSpecialSymbols) turn " " into "_" and ":" into "__"; spaces are dropped, other separators kept.
    """
    name = str(port).lower().replace("__", ":")
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"[\s_]+", "", name)).strip("_")


def _remoteAlias(entry):
    """Return the isAlias URN of a cloud (WAN peer) entry."""
    return str(_field(entry, "DeviceInfo").get("name", ""))


def _speedText(speed):
    """Human readable speed for a value in Mb/s."""
    if speed <= 0:
        return "unknown speed"
    if speed >= 1000000:
        return f"{speed / 1000000:g}T"
    return f"{speed / 1000:g}G" if speed >= 1000 else f"{speed}M"


def _linkState(link):
    """Return "down" or the speed text of one physical link."""
    return DOWN_LINK if link["down"] else _speedText(link["speed"])


def _state(value):
    """Normalise a reported service state to one of STATES."""
    state = str(value).upper()
    state = STATE_ALIASES.get(state, state)
    return state if state in STATES else "UNKNOWN"


def _worst(states):
    """Return the most severe state (UNKNOWN when there are none)."""
    return max(states, key=STATES.index, default="UNKNOWN")


def summarizeServiceStates(rows, now):
    """Return {"hosts": {hostname: [entry]}, "frontend": [entry]} from servicestates rows; rows older than SERVICE_DEAD_TIMEOUT count as UNKNOWN."""
    out = {"hosts": {}, "frontend": []}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        age = now - _int(row.get("updatedate"))
        state = _state(row.get("servicestate")) if age < SERVICE_DEAD_TIMEOUT else "UNKNOWN"
        detail = ""
        if age >= SERVICE_DEAD_TIMEOUT:
            detail = f"no report for {age // 60} min"
        elif state != "OK" and str(row.get("exc", "")) not in ("", NO_EXCEPTION):
            detail = str(row.get("exc")).splitlines()[0][:120]
        entry = {"service": str(row.get("servicename", "")), "state": state, "detail": detail}
        host = str(row.get("hostname", ""))
        (out["frontend"] if host == FRONTEND_HOST else out["hosts"].setdefault(host, [])).append(entry)
    for entries in [out["frontend"], *out["hosts"].values()]:
        entries.sort(key=lambda entry: entry["service"])
    return out


def _vsw(active):
    """Return the L2 connections (vsw) of activeDeltas output."""
    vsw = _field(active, "vsw")
    return {str(key): val for key, val in vsw.items() if isinstance(val, dict)}


def _aliases(value):
    """Return isAlias values as a list of strings."""
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value] if isinstance(value, list) else []


def activePath(active, connid):
    """Return {"id", "state", "hops": {device: {portKey: hop}}, "aliases"} for one active L2 connection, or None if it is not active."""
    entry = _vsw(active).get(connid)
    if entry is None:
        return None
    hops = {}
    aliases = set(_aliases(entry.get("isAlias")))
    for device, ports in entry.items():
        if str(device).startswith("_") or not isinstance(ports, dict):
            continue
        for port, vals in ports.items():
            if str(port).startswith("_") or not isinstance(vals, dict):
                continue
            vlan = _field(vals, "hasLabel").get("value")
            hops.setdefault(str(device), {})[portKey(port)] = {
                "port": str(port),
                "vlan": vlan if isinstance(vlan, int) else None,
                "state": str(_field(vals, "_params").get("networkstatus", "")),
            }
            aliases.update(_aliases(vals.get("isAlias")))
    return {"id": connid, "state": str(_field(entry, "_params").get("networkstatus", "")), "hops": hops, "aliases": sorted(aliases)}


def _pathVlans(path):
    """Return the sorted VLANs used along a path."""
    return sorted({hop["vlan"] for ports in path["hops"].values() for hop in ports.values() if hop["vlan"] is not None})


def activePaths(active):
    """Return [{"id", "state", "vlans", "devices"}] for every active L2 connection, ordered by VLAN."""
    out = []
    for connid in _vsw(active):
        path = activePath(active, connid)
        out.append({"id": path["id"], "state": path["state"], "vlans": _pathVlans(path), "devices": sorted(path["hops"])})
    return sorted(out, key=lambda item: (item["vlans"], item["id"]))


def _cloudOnPath(entry, path):
    """Return True if a path uses a WAN peer or LAN node: its alias is on the path, or the path uses the switch port (or a member) facing it."""
    if _remoteAlias(entry) in path["aliases"]:
        return True
    for link in _field(entry, "topo").values():
        device = link.get("device") if isinstance(link, dict) else None
        if not isinstance(device, str) or device not in path["hops"]:
            continue
        members = link.get("members") if isinstance(link.get("members"), dict) else {}
        if any(portKey(port) in path["hops"][device] for port in [link.get("localport") or "", *members] if port):
            return True
    return False


def _selectDevices(topology, switches, servers, path):  # skipcq: PY-R1000
    """Return {name: devtype} for devices that pass the filters; WAN peers and LAN nodes follow their switch, a path keeps only its devices."""
    selected = {}
    for name, entry in topology.items():
        devtype = _field(entry, "DeviceInfo").get("type")
        if devtype not in TIERS:
            continue
        if devtype == "switch" and switches and name not in switches:
            continue
        if devtype == "server" and servers and name not in servers:
            continue
        if devtype in PORT_PEERS and switches:
            peers = [val.get("device") for val in _field(entry, "topo").values() if isinstance(val, dict)]
            if not any(isinstance(peer, str) and peer in switches for peer in peers):
                continue
        if path is not None and name not in path["hops"] and not (devtype in PORT_PEERS and _cloudOnPath(entry, path)):
            continue
        selected[str(name)] = devtype
    return selected


def _end(port, lag="", local=False):
    """One end of a physical link; local means the port name comes from the device itself (preferred for display)."""
    return {"port": str(port), "lag": str(lag or ""), "local": local}


def _physicalLinks(name, localPort, peer, remote):
    """Return [(ends, speed, alias, down)] for one topology entry; WAN port-channels expand into their member links."""
    port = remote.get("port")
    down = remote.get("down") is True
    if not isinstance(port, dict):
        ends = {name: _end(localPort, remote.get("portchannel"), True), peer: _end(port, remote.get("remoteportchannel"))}
        return [(ends, _int(remote.get("bandwidth")), "", down)]
    # WAN peer entry: name is the cloud device, localPort the remote port, remote["localport"] the switch port.
    alias = str(port.get("isAlias", ""))
    switchPort = str(remote.get("localport") or "")
    members = remote.get("members") if isinstance(remote.get("members"), dict) else {}
    if members:
        membersDown = remote.get("membersdown") if isinstance(remote.get("membersdown"), list) else []
        return [({name: _end(localPort, localPort), peer: _end(member, switchPort, True)}, _int(speed), alias, member in membersDown) for member, speed in members.items()]
    return [({name: _end(localPort), peer: _end(switchPort, local=True)}, _int(remote.get("bandwidth")), alias, down)]


def _mergeLink(merged, ends, speed, alias, down):
    """Record one reported physical link, keeping the device's own port names, the highest speed and any down report."""
    link = merged.setdefault(frozenset((dev, portKey(end["port"])) for dev, end in ends.items()), {"ends": ends, "speed": 0, "wan": alias, "down": False})
    for dev, end in ends.items():
        known = link["ends"][dev]
        if end["local"] and not known["local"]:
            known.update(port=end["port"], local=True)
        known["lag"] = known["lag"] or end["lag"]
    link["speed"] = max(link["speed"], speed)
    link["down"] = link["down"] or down


def _collectLinks(topology, devices):
    """Return {(devA, devB): [link]} for physical links whose both ends are selected.

    A link reported by both devices is merged even when they spell the ports differently (LLDP local vs remote names).
    """
    merged = {}
    for name in devices:
        for localPort, remote in _field(topology[name], "topo").items():
            if not isinstance(remote, dict):
                continue
            peer = remote.get("device")
            if not isinstance(peer, str) or peer == name or peer not in devices:
                continue
            # A LAN node has no ports of its own; its topo keys only repeat the switch port names.
            for physical in _physicalLinks(name, "" if devices[name] == "lan" else str(localPort), peer, remote):
                _mergeLink(merged, *physical)
    pairs = {}
    for link in merged.values():
        pairs.setdefault(tuple(sorted(link["ends"])), []).append(link)
    return pairs


def _onPath(link, path):
    """Return True if the path uses this link: a port (or its port-channel) at either end is a hop, or it is the path's WAN link."""
    for dev, end in link["ends"].items():
        ports = path["hops"].get(dev, {})
        if portKey(end["port"]) in ports or (end["lag"] and portKey(end["lag"]) in ports):
            return True
    return bool(link["wan"]) and link["wan"] in path["aliases"]


def _edgeVlans(links, path):
    """Return the VLANs on the path's actual ports or port-channels for these physical links."""
    vlans = set()
    for link in links:
        if not _onPath(link, path):
            continue
        for dev, end in link["ends"].items():
            hops = path["hops"].get(dev, {})
            for port in (end["port"], end["lag"]):
                hop = hops.get(portKey(port)) if port else None
                if hop and hop["vlan"] is not None:
                    vlans.add(str(hop["vlan"]))
    return sorted(vlans)


def _deviceStates(topology, devices, health):
    """Return {name: (state, issues)}: servers from their agent service states, switches from the last switch fetch."""
    out = {}
    for name, devtype in devices.items():
        if devtype == "server":
            entries = health["hosts"].get(name, [])
            issues = [f"{name}: {entry['service']} {entry['state']}" + (f" - {entry['detail']}" if entry["detail"] else "") for entry in entries if entry["state"] != "OK"]
            out[name] = (_worst(entry["state"] for entry in entries), issues or ([] if entries else [f"{name}: no agent service reports"]))
        elif devtype == "switch" and "errors" in _field(topology[name], "DeviceInfo"):
            errors = _int(_field(topology[name], "DeviceInfo").get("errors"))
            out[name] = ("FAILED", [f"{name}: last switch fetch failed ({errors} error{'' if errors == 1 else 's'})"]) if errors else ("OK", [])
    return out


def _plural(count, noun):
    """Return "1 link", "2 links", "2 switches"."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}{'es' if noun.endswith('h') else 's'}"


def _linkPorts(link):
    """Describe one physical link for the edge tooltip: both ends and the speed (or down)."""
    ends = [f"{dev}:{end['port']}" if end["port"] else dev for dev, end in sorted(link["ends"].items())]
    return f"{ends[0]} <-> {ends[1]} ({_linkState(link)})"


def _detail(devtype, links, state, alias):
    """The metadata line under a device name, e.g. "1 link · 100G · agent OK"; a WAN peer shows its remote switch:port."""
    if alias:
        return ":".join(alias.split(":")[-2:])
    parts = [_plural(len(links), "link") if links else "no links"]
    speeds = {_linkState(link) for link in links} - {"unknown speed"}
    if len(speeds) == 1:
        parts.append(speeds.pop())
    if state is not None:
        parts.append(f"agent {state}" if devtype == "server" else ("fetch error" if state == "FAILED" else "fetch OK"))
    return " · ".join(parts)


def _subtitle(devices, health, path):
    """Device counts, frontend health and the selected path, e.g. "1 switch, 39 servers, 0 WAN peers; frontend OK"."""
    counts = Counter(devices.values())
    nouns = ([("site", "site")] if counts["site"] else []) + [("switch", "switch"), ("server", "server"), ("cloud", "WAN peer")]
    parts = [", ".join(_plural(counts[tier], noun) for tier, noun in nouns)]
    if health is not None:
        parts.append(f"frontend {_worst(entry['state'] for entry in health['frontend'])}")
    if path is not None:
        vlans = sorted({hop["vlan"] for ports in path["hops"].values() for hop in ports.values() if hop["vlan"] is not None})
        parts.append(f"path VLAN {', '.join(str(vlan) for vlan in vlans) or '-'} ({path['state'] or 'unknown'})")
    return "; ".join(parts)


def _idlePlaceholders(topology, devices, pairs):
    """Return the switches whose only links are to their own LAN node, and those LAN nodes: a configured stand-in with no device behind it."""
    idle = set()
    for name, devtype in devices.items():
        if devtype != "switch" or _int(_field(topology[name], "DeviceInfo").get("errors")):
            continue
        peers = {dev for pair in pairs if name in pair for dev in pair} - {name}
        if all(devices[peer] == "lan" for peer in peers):
            idle.update({name, *peers})
    return idle


# pylint: disable-next=too-many-locals
def buildGraph(topology, sitename, filters=None, health=None):  # skipcq: PY-R1000
    """Return the graph the topology viewer draws, from topology.json content.

    filters may hold "switch"/"server" name lists and a "path" from activePath; health comes from summarizeServiceStates.
    Every device carries its role (cloud, site, switch, server, lan), its health state when known, and a metadata line.
    """
    topology = topology if isinstance(topology, dict) else {}
    filters = filters or {}
    path = filters.get("path")
    devices = _selectDevices(topology, set(filters.get("switch") or []), set(filters.get("server") or []), path)
    pairs = _collectLinks(topology, devices)
    idle = _idlePlaceholders(topology, devices, pairs)
    if set(devices) - idle:
        devices = {name: devtype for name, devtype in devices.items() if name not in idle}
        pairs = {pair: links for pair, links in pairs.items() if not idle & set(pair)}
    states = _deviceStates(topology, devices, health) if health is not None else {}
    linksOf = {}
    for (left, right), links in pairs.items():
        linksOf.setdefault(left, []).extend(links)
        linksOf.setdefault(right, []).extend(links)
    nodes = []
    for name, devtype in sorted(devices.items()):
        alias = _remoteAlias(topology[name]) if devtype == "cloud" else ""
        state, issues = states.get(name, (None, []))
        nodes.append(
            {
                "id": name,
                "label": name,
                "site": "WAN" if devtype == "cloud" else sitename,
                "kind": "switch" if devtype in ("switch", "site") else "host",
                "role": devtype,
                "state": state,
                "detail": _detail(devtype, linksOf.get(name, []), state, alias),
                "issues": issues,
                "ports": [],
                "vlans": [],
                "ips": [],
                "macs": [],
                "joint": None,
                "degree": len({dev for pair in pairs if name in pair for dev in pair} - {name}),
                "endpoint": devtype == "server",
            }
        )
    edges = []
    for (left, right), links in sorted(pairs.items()):
        if path is not None and not any(_onPath(link, path) for link in links):
            continue
        cloud = PORT_PEERS[0] in (devices[left], devices[right])
        vlans = _edgeVlans(links, path) if path else []
        speeds = sorted({_linkState(link) for link in links if not link["down"]} - {"unknown speed"})
        edges.append(
            {
                "id": f"edge-{len(edges)}",
                "source": left,
                "target": right,
                "vlans": vlans,
                "ports": [_linkPorts(link) for link in links],
                "speed": speeds[0] if len(speeds) == 1 else "",
                "down": all(link["down"] for link in links),
                "sessions": [],
                "scope": "interdomain" if cloud else "internal",
            }
        )
    status = _worst(entry["state"] for entry in health["frontend"]) if health is not None else None
    return {"name": f"{sitename} topology", "subtitle": _subtitle(devices, health, path), "status": status, "nodes": nodes, "edges": edges}
