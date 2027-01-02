#!/usr/bin/env python3
"""
SenseOMonitor checks SiteRM active instances and isAlias links against every SENSE-O orchestrator logged in with siterm-sense-login.

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2026/11/24
"""

import calendar
import json
import re
import sys
import time

import httpx
from SiteRMLibs.CustomExceptions import (
    SENSEO_API_ERROR,
    SENSEO_AUTH_FAILED,
    SENSEO_DRIVER_DEGRADED,
    SENSEO_DRIVER_DISABLED,
    SENSEO_DRIVER_DOWN,
    SENSEO_INSTANCE_MISMATCH,
    SENSEO_ISALIAS_MISMATCH,
    SENSEO_ISALIAS_PORT_MISSING,
    SENSEO_VLAN_NO_OVERLAP,
    IssuesWithAuth,
)
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.MainUtilities import (
    getActiveDeltas,
    getDBConn,
    getLoggingObject,
    getSiteNameFromConfig,
    getUTCnow,
    getVal,
)
from SiteRMLibs.SenseOClient import HTTP_TIMEOUT, SenseOClient
from SiteRMLibs.Warnings import Warnings

COMPONENT = "SenseOMonitor"
CHECK_INTERVAL = 600
MANIFEST_INTERVAL = 6 * 3600
ALIAS_INTERVAL = 3600
# The isAlias query runs over the whole SENSE-O model, so it gets a longer read timeout than other calls.
ALIAS_TIMEOUT = 2 * HTTP_TIMEOUT
# Daemonizer aborts a run after 180 s; no new request starts after this many seconds.
TIME_BUDGET = 90
CONN_RE = re.compile(r"conn\+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.IGNORECASE)
VLAN_RE = re.compile(r"(\d{1,5})(?:-(\d{1,5}))?", re.ASCII)
NOT_FOUND = "NOT FOUND"
NOT_VISIBLE = "NOT VISIBLE"
ERROR = "ERROR"
PLACEHOLDER_ALIAS = "?isAlias?"
# Driver states: how SiteRM and the orchestrator see the SiteRM driver of this site.
DRIVER_UP, DRIVER_DEGRADED, DRIVER_DOWN, DRIVER_DISABLED, DRIVER_UNREGISTERED = "UP", "DEGRADED", "DOWN", "DISABLED", "NOT REGISTERED"
DRIVER_CODES = {DRIVER_DEGRADED: SENSEO_DRIVER_DEGRADED, DRIVER_DOWN: SENSEO_DRIVER_DOWN, DRIVER_DISABLED: SENSEO_DRIVER_DISABLED}
# The orchestrator refreshes its drivers every few minutes; older than this is not refreshing.
DRIVER_STALE = 1800
# The orchestrator model may trail the newest SiteRM model by at most this long.
MODEL_LAG = 1800

# pylint: disable=line-too-long
# All-hops instance manifest, same template as sense-rtmon RTMonLibs/SenseAPI.py s_getManifest.
MANIFEST_TEMPLATE = {
    "Ports": [
        {
            "Port": "?terminal?",
            "Name": "?port_name?",
            "Vlan": "?vlan?",
            "Mac": "?port_mac?",
            "IPv6": "?port_ipv6?",
            "IPv4": "?port_ipv4?",
            "Node": "?node_name?",
            "Peer": "?peer?",
            "Site": "?site?",
            "Host": [
                {
                    "Interface": "?host_port_name?",
                    "Name": "?host_name?",
                    "IPv4": "?ipv4?",
                    "IPv6": "?ipv6?",
                    "Mac": "?mac?",
                    "sparql": (
                        "SELECT DISTINCT ?host_port ?ipv4 ?ipv6 ?mac WHERE { ?host_vlan_port nml:isAlias ?vlan_port. ?host_port nml:hasBidirectionalPort ?host_vlan_port. "
                        'OPTIONAL {?host_vlan_port mrs:hasNetworkAddress  ?ipv4na. ?ipv4na mrs:type "ipv4-address". ?ipv4na mrs:value ?ipv4.} OPTIONAL {?host_vlan_port '
                        'mrs:hasNetworkAddress  ?ipv6na. ?ipv6na mrs:type "ipv6-address". ?ipv6na mrs:value ?ipv6.} OPTIONAL {?host_vlan_port mrs:hasNetworkAddress  ?macana. '
                        '?macana mrs:type "mac-address". ?macana mrs:value ?mac.} FILTER NOT EXISTS {?sw_svc mrs:providesSubnet ?vlan_subnt. ?vlan_subnt '
                        "nml:hasBidirectionalPort ?host_vlan_port.} }"
                    ),
                    "sparql-ext": (
                        "SELECT DISTINCT ?host_name ?host_port_name  WHERE {?host a nml:Node. ?host nml:hasBidirectionalPort ?host_port. OPTIONAL {?host nml:name ?host_name.} "
                        'OPTIONAL {?host_port mrs:hasNetworkAddress ?na_pn. ?na_pn mrs:type "sense-rtmon:name". ?na_pn mrs:value ?host_port_name.} }'
                    ),
                    "required": "false",
                }
            ],
            "sparql": (
                "SELECT DISTINCT  ?vlan_port  ?vlan  WHERE { ?subnet a mrs:SwitchingSubnet. ?subnet nml:hasBidirectionalPort ?vlan_port. ?vlan_port nml:hasLabel ?vlan_l. ?vlan_l nml:value ?vlan. }"
            ),
            "sparql-ext": (
                "SELECT DISTINCT ?terminal ?port_name ?node_name ?peer ?site ?port_mac ?port_ipv4 ?port_ipv6 WHERE { { ?node a nml:Node. ?node nml:name ?node_name. "
                "?node nml:hasBidirectionalPort ?terminal. ?terminal nml:hasBidirectionalPort ?vlan_port. OPTIONAL { ?terminal mrs:hasNetworkAddress ?na_pn. ?na_pn "
                'mrs:type "sense-rtmon:name". ?na_pn mrs:value ?port_name. } OPTIONAL { ?terminal nml:isAlias ?peer. } OPTIONAL { ?site nml:hasNode ?node. } OPTIONAL '
                "{ ?site nml:hasTopology ?sub_site. ?sub_site nml:hasNode ?node. } OPTIONAL { ?terminal mrs:hasNetworkAddress ?naportmac. ?naportmac mrs:type "
                '"mac-address". ?naportmac mrs:value ?port_mac. } OPTIONAL { ?vlan_port mrs:hasNetworkAddress ?ipv4na. ?ipv4na mrs:type "ipv4-address". ?ipv4na '
                'mrs:value ?port_ipv4. } OPTIONAL { ?vlan_port mrs:hasNetworkAddress ?ipv6na. ?ipv6na mrs:type "ipv6-address". ?ipv6na mrs:value ?port_ipv6. } } UNION '
                "{ ?site a nml:Topology. ?site nml:name ?node_name. ?site nml:hasBidirectionalPort ?terminal. ?terminal nml:hasBidirectionalPort ?vlan_port. OPTIONAL "
                '{ ?terminal mrs:hasNetworkAddress ?na_pn. ?na_pn mrs:type "sense-rtmon:name". ?na_pn mrs:value ?port_name. } OPTIONAL { ?terminal nml:isAlias ?peer. '
                '} OPTIONAL { ?terminal mrs:hasNetworkAddress ?naportmac. ?naportmac mrs:type "mac-address". ?naportmac mrs:value ?port_mac. } OPTIONAL { ?vlan_port '
                'mrs:hasNetworkAddress ?ipv4na. ?ipv4na mrs:type "ipv4-address". ?ipv4na mrs:value ?port_ipv4. } OPTIONAL { ?vlan_port mrs:hasNetworkAddress ?ipv6na. '
                '?ipv6na mrs:type "ipv6-address". ?ipv6na mrs:value ?port_ipv6. } } }'
            ),
            "required": "true",
        }
    ]
}

# Every port with a VLAN range and its isAlias, same template as sense-o-py-client examples/sparql_vlan_overlap/vlanoverlap.py.
ALIAS_TEMPLATE = {
    "Ports": [
        {
            "isAlias": "?isAlias?",
            "source_port": "?source_port?",
            "vlan_range": "?vlan_values?",
            "sparql": """SELECT DISTINCT ?source_port ?isAlias ?vlan_range ?vlan_values
                    WHERE {
                    ?source_port ?anyProp1 ?vlan_range .
                    FILTER regex(str(?anyProp1), "hasLabelGroup$")

                    ?vlan_range ?anyProp2 ?vlan_values .
                    FILTER regex(str(?anyProp2), "values$")

                    OPTIONAL {
                        ?source_port ?isAliasProp ?isAlias .
                        FILTER regex(str(?isAliasProp), "isAlias$")
                    }
                    }""",
        }
    ]
}
# pylint: enable=line-too-long


def sitePrefix(config, sitename):
    """Return the URN prefix of this site's ports, e.g. urn:ogf:network:example.org:2024."""
    return f"{config.get('prefixes', 'site')}:{config.get(sitename, 'domain')}:{config.get(sitename, 'year')}"


def activeInstances(output):
    """Return the sorted SENSE-O instance UUIDs found in the active deltas."""
    uuids = set()
    for section in output.values():
        if isinstance(section, dict):
            for key in section:
                match = CONN_RE.search(str(key))
                if match:
                    uuids.add(match[1].lower())
    return sorted(uuids)


def _vlans(value):
    """Return the set of VLANs in a SENSE-O range string such as 3600-3619,3870."""
    vlans = set()
    for item in re.split(r"[\s,]+", str(value or "")):
        match = VLAN_RE.fullmatch(item)
        if match:
            vlans.update(range(max(int(match[1]), 1), min(int(match[2] or match[1]), 4094) + 1))
    return vlans


def _ranges(vlans):
    """Return a VLAN set as a compact range string such as 1-3,5."""
    out = []
    for vlan in sorted(vlans):
        if out and out[-1][1] == vlan - 1:
            out[-1][1] = vlan
        else:
            out.append([vlan, vlan])
    return ",".join(str(low) if low == high else f"{low}-{high}" for low, high in out)


def _content(row):
    """Return a copy of a result row's content, or {} for no row."""
    return dict(row["content"]) if row and isinstance(row.get("content"), dict) else {}


def _text(value, limit=255):
    """Return a value as a single-line string of at most limit characters."""
    return " ".join(str(value).split())[:limit]


def _instanceInfo(data):
    """Return the stored fields of a GET /instance/{uuid} answer: stability, requestor, creation and the requested service."""
    info = {key: data[key] for key in ("configState", "lastState", "alias", "owner", "owners", "timestamp", "type", "archived", "locked", "drifted") if key in data}
    # The last intent is the current request; its JSON is the intent as submitted to SENSE-O.
    intents = [item for item in data.get("intents", []) if isinstance(item, dict)]
    if intents:
        info.update({key: intents[-1][key] for key in ("provisioned", "creation_time") if key in intents[-1]})
        try:
            request = json.loads(intents[-1]["json"])["data"]
            request.pop("uuid", None)
            info["request"] = request
        except (KeyError, ValueError, TypeError):
            pass
    return info


def _instanceStatus(resp):
    """Map a GET /instance/{uuid} response to (status, error, info)."""
    if resp.status_code in (401, 403):
        return NOT_VISIBLE, f"HTTP {resp.status_code}", {}
    if resp.status_code in (400, 404, 410):
        return NOT_FOUND, f"HTTP {resp.status_code}", {}
    if resp.status_code != 200:
        return ERROR, f"HTTP {resp.status_code}", {}
    try:
        data = resp.json()
    except ValueError:
        data = None
    status = _text(data.get("state", "")) if isinstance(data, dict) else ""
    return (status, "", _instanceInfo(data)) if status else (ERROR, "unexpected status response", {})


def _isoTime(value):
    """Return the unix time of a SENSE-O UTC timestamp such as 2026-11-30T14:14:30.383Z or ...000+0000, or 0."""
    try:
        return calendar.timegm(time.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def classifyDriver(entry, modelTime, now):
    """Return (state, reason) of the SiteRM driver as the orchestrator lists it; modelTime is the newest SiteRM model time."""
    if entry is None:
        return DRIVER_UNREGISTERED, "the orchestrator has no driver for this site"
    status, health, errors = entry.get("status"), entry.get("health"), entry.get("errors", 0)
    detail = f"status {status}, health {health}, {errors} errors"
    if status == "DISABLED":
        return DRIVER_DISABLED, detail
    if status != "PLUGGED":
        return DRIVER_DOWN, f"{detail}, the driver is not plugged in"
    if health == "UNHEALTHY":
        return DRIVER_DOWN, detail
    updated, version = _isoTime(entry.get("updateTime")), _isoTime(entry.get("version"))
    if not updated or now - updated > DRIVER_STALE:
        return DRIVER_DOWN, f"{detail}, not refreshed by the orchestrator for {(now - updated) // 60 if updated else 'unknown'} min"
    problems = [detail] if health != "HEALTHY" or errors else []
    # The orchestrator leaves "version" empty between model pulls while its own probe says HEALTHY, so only a present, old version counts.
    if modelTime and version and modelTime - version > MODEL_LAG:
        problems.append(f"the orchestrator model is {(modelTime - version) // 60} min older than SiteRM's newest model")
    return (DRIVER_DEGRADED, "; ".join(problems)) if problems else (DRIVER_UP, detail)


def _driverStatus(resp, topology, modelTime, now):
    """Map a GET /driver response to (state, error, content fields); only the listing is used, never the per-driver secrets."""
    if resp.status_code != 200:
        return ERROR, f"HTTP {resp.status_code}", {}
    try:
        listing = resp.json()
    except ValueError:
        listing = None
    if not isinstance(listing, list):
        return ERROR, "unexpected driver response", {}
    drivers = [item for item in listing if isinstance(item, dict) and item.get("topologyUri") == topology]
    # A site could be listed twice (an old, disabled entry); prefer the one that is plugged in.
    entry = next((item for item in drivers if item.get("status") == "PLUGGED"), drivers[0] if drivers else None)
    state, reason = classifyDriver(entry, modelTime, now)
    keys = ("id", "status", "health", "errors", "locked", "restricted", "version", "updateTime", "driverEjbPath")
    return state, "", {"reason": reason, "modelTime": modelTime, "topology": topology, "listed": len(drivers), "driver": {key: entry[key] for key in keys if key in entry} if entry else {}}


def _manifest(client, uuid):
    """Fetch the all-hops manifest of one instance; returns the content fields to store."""
    try:
        resp = client.request("POST", f"/service/manifest/{uuid}/json", content=json.dumps(MANIFEST_TEMPLATE), headers={"Content-Type": "application/json"})
        if resp.status_code != 200:
            return {"manifesterror": f"HTTP {resp.status_code}", "manifestdate": 0}
        return {"manifest": json.loads(resp.json()["jsonTemplate"]), "manifestdate": getUTCnow(), "manifesterror": ""}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as ex:
        return {"manifesterror": type(ex).__name__, "manifestdate": 0}


def _domain(urn):
    """Return the urn:ogf:network:<domain>:<year> part of a port URN."""
    return ":".join(urn.split(":")[:5])


def _aliasPorts(rows):
    """Return {port: {"aliases": set, "vlans": set}} from the rows of an isAlias manifest."""
    ports = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("source_port"), str):
            continue
        port = ports.setdefault(row["source_port"], {"aliases": set(), "vlans": set()})
        if isinstance(row.get("isAlias"), str) and row["isAlias"] not in ("", PLACEHOLDER_ALIAS):
            port["aliases"].add(row["isAlias"])
        port["vlans"] |= _vlans(row.get("vlan_range"))
    return ports


def classifyAliases(rows, prefix):
    """Check the isAlias links and VLAN ranges of this site's ports in an isAlias manifest; returns (warnings, pairs)."""
    ports = _aliasPorts(rows)
    ours = f"{prefix}:"
    modeled = {_domain(name) for name in ports}
    warnings, pairs, seen = [], [], set()
    for name in sorted(ports):
        for alias in sorted(ports[name]["aliases"]):
            if not (name.startswith(ours) or alias.startswith(ours)):
                continue
            peer = ports.get(alias)
            if peer is None:
                # A peer domain with no port in the model (often a non-SENSE network) cannot lose a port; our own ports always count.
                if alias.startswith(ours) or _domain(alias) in modeled:
                    warnings.append([f"{name} isAlias {alias}, but {alias} is missing from the orchestrator model or has no VLAN range.", SENSEO_ISALIAS_PORT_MISSING])
            elif peer["aliases"] and name not in peer["aliases"]:
                warnings.append([f"{name} isAlias {alias}, but {alias} isAlias {', '.join(sorted(peer['aliases']))}.", SENSEO_ISALIAS_MISMATCH])
            elif tuple(sorted((name, alias))) not in seen:
                seen.add(tuple(sorted((name, alias))))
                local, remote = (name, alias) if name.startswith(ours) else (alias, name)
                localv, remotev = ports[local]["vlans"], ports[remote]["vlans"]
                if localv and remotev and not localv & remotev:
                    warnings.append([f"No common VLANs between {local} ({_ranges(localv)}) and {remote} ({_ranges(remotev)}).", SENSEO_VLAN_NO_OVERLAP])
                pairs.append({"port": local, "peer": remote, "common": _ranges(localv & remotev), "onlyPort": _ranges(localv - remotev), "onlyPeer": _ranges(remotev - localv)})
    return warnings, pairs


def evaluate(rows, orchs, uuids):  # pylint: disable=too-many-branches
    """Return the (message, code) findings of the stored results for the active instances."""
    findings, statuses, drivers = [], {}, {}
    for row in rows:
        content = _content(row)
        if row["checktype"] == "isalias":
            findings += [tuple(item) for item in content.get("warnings", []) if isinstance(item, list) and len(item) == 2]
        elif row["checktype"] == "driver":
            drivers[row["orchestrator"]] = (row["status"], content.get("reason", ""), content.get("error", ""))
        elif row["checktype"] == "instance":
            statuses.setdefault(row["checkkey"], {})[row["orchestrator"]] = (row["status"], content.get("error", ""))
    for orch, (state, reason, error) in sorted(drivers.items()):
        if state == ERROR:
            findings.append((f"SENSE-O {orch}: driver status check failed ({error}).", SENSEO_API_ERROR))
        elif state in DRIVER_CODES:
            findings.append((f"SiteRM driver at {orch} is {state}: {reason}.", DRIVER_CODES[state]))
    # A site is normally registered at one orchestrator, so it is only a problem when none of them knows it.
    if orchs and all(drivers.get(orch, ("",))[0] == DRIVER_UNREGISTERED for orch in orchs):
        findings.append((f"SiteRM driver is not registered at {', '.join(orchs)}.", SENSEO_DRIVER_DOWN))
    for uuid in uuids:
        seen = statuses.get(uuid, {})
        for orch, (status, error) in sorted(seen.items()):
            if status == ERROR:
                findings.append((f"SENSE-O {orch}: status check of instance {uuid} failed ({error}).", SENSEO_API_ERROR))
            elif status.upper() == "CANCEL - READY" or "FAILED" in status.upper():
                findings.append((f"Instance {uuid} is active in SiteRM but {status} at {orch}.", SENSEO_INSTANCE_MISMATCH))
        if orchs and all(seen.get(orch, ("",))[0] == NOT_FOUND for orch in orchs):
            findings.append((f"Instance {uuid} is active in SiteRM but unknown to {', '.join(orchs)}.", SENSEO_INSTANCE_MISMATCH))
    return findings


class SenseOMonitor(Warnings):
    """SENSE-O monitor main process; reports problems as warnings only."""

    def __init__(self, config, sitename):
        super().__init__()
        self.config = config if config else getGitConfig()
        self.sitename = sitename
        self.logger = getLoggingObject(config=self.config, service=COMPONENT)
        self.dbI = getVal(getDBConn(COMPONENT, self), sitename=self.sitename)
        self.nextRun = 0
        self.loginIds = None
        self.checked = ([], [])
        self.logger.info("====== %s Start Work. Sitename: %s", COMPONENT, self.sitename)

    def refreshthread(self):
        """Call to refresh thread for this specific class and reset parameters"""
        self.config = getGitConfig()

    def startwork(self):
        """Run the due checks and raise the current findings as a ServiceWarning; never fails the service."""
        try:
            findings = self._findings()
        except Exception as ex:
            self.logger.exception("SENSE-O monitor run failed")
            findings = [(f"SENSE-O monitor run failed: {type(ex).__name__}", SENSEO_API_ERROR)]
        findings = list(dict.fromkeys((" ".join(str(msg).split()), code) for msg, code in findings))
        # Forget counters of findings that went away, so a finding is raised once it was seen in 5 runs in a row.
        for msg in set(self.warningscounters) - {msg for msg, _ in findings}:
            del self.warningscounters[msg]
        for msg, code in findings:
            self.addWarning(msg, code)
        self.checkAndRaiseWarnings()

    def _findings(self):
        """Check every CHECK_INTERVAL or when the logins change; returns the current findings."""
        logins = self.dbI.get("senseotokens", orderby=["orchestrator", "asc"])
        uuids = activeInstances(getActiveDeltas(self)["output"])
        loginIds = [row["id"] for row in logins]
        if getUTCnow() >= self.nextRun or loginIds != self.loginIds:
            self.nextRun, self.loginIds = getUTCnow() + CHECK_INTERVAL, loginIds
            self.checked = (self.checkAll(logins, uuids), self._cleanup(logins, uuids))
        return self.checked[0] + evaluate(self.checked[1], [row["orchestrator"] for row in logins], uuids)

    def checkAll(self, logins, uuids):
        """Run the due checks at every logged-in orchestrator; returns the auth and API findings."""
        findings = []
        start = getUTCnow()
        with httpx.Client(timeout=HTTP_TIMEOUT) as http:
            for idx, row in enumerate(logins, 1):
                # Each orchestrator gets a share of the budget, so a slow one cannot starve the rest.
                deadline = start + TIME_BUDGET * idx // len(logins)
                try:
                    client = SenseOClient(self.dbI, row, http)
                    self._checkDriver(client, deadline)
                    self._checkAliases(client, deadline)
                    self._checkInstances(client, uuids, deadline)
                except IssuesWithAuth as ex:
                    findings.append((str(ex), SENSEO_AUTH_FAILED))
                except httpx.HTTPError as ex:
                    findings.append((f"SENSE-O {row['orchestrator']} request failed: {ex!r}", SENSEO_API_ERROR))
                except Exception as ex:
                    self.logger.exception("SENSE-O checks for %s failed", row["orchestrator"])
                    findings.append((f"SENSE-O checks for {row['orchestrator']} failed: {type(ex).__name__}", SENSEO_API_ERROR))
        return findings

    def _rows(self, orch, checktype):
        """Return the stored results of one check type at one orchestrator."""
        return self.dbI.get("senseomonitor", search=[["orchestrator", orch], ["checktype", checktype]])

    def _store(self, old, **row):
        """Update the old result row, or insert a new one."""
        row.update(status=row["status"][:255], updatedate=getUTCnow())
        if old:
            self.dbI.update("senseomonitor", [{"id": old["id"], **row}])
        else:
            self.dbI.insert("senseomonitor", [{**row, "insertdate": getUTCnow()}])

    def _checkDriver(self, client, deadline):
        """Store how the orchestrator sees this site's SiteRM driver (up, degraded, down, disabled or not registered)."""
        if getUTCnow() >= deadline:
            return
        orch = client.row["orchestrator"]
        old = next(iter(self._rows(orch, "driver")), None)
        models = self.dbI.get("models", orderby=["insertdate", "DESC"], limit=1)
        modelTime = int(models[0]["insertdate"]) if models else 0
        try:
            state, error, content = _driverStatus(client.request("GET", "/driver"), sitePrefix(self.config, self.sitename), modelTime, getUTCnow())
        except httpx.HTTPError as ex:
            state, error, content = ERROR, type(ex).__name__, {}
        # Keep the last known details while the orchestrator does not answer.
        self._store(old, orchestrator=orch, checktype="driver", checkkey="driver", status=state, content={**_content(old), **content, "error": error})

    def _checkAliases(self, client, deadline):
        """Hourly isAlias and VLAN range check of this site's ports in the orchestrator model."""
        orch = client.row["orchestrator"]
        old = next(iter(self._rows(orch, "isalias")), None)
        if getUTCnow() >= deadline or (old and old["status"] != ERROR and getUTCnow() - old["updatedate"] < ALIAS_INTERVAL):
            return
        body = f"<serviceManifest> <serviceUUID></serviceUUID><jsonTemplate>{json.dumps(ALIAS_TEMPLATE)}</jsonTemplate></serviceManifest>"
        try:
            resp = client.request("POST", "/service/manifest", content=body, headers={"Content-Type": "application/xml"}, timeout=ALIAS_TIMEOUT)
            reason, ports = f"HTTP {resp.status_code}", None
            if resp.status_code == 200:
                ports = json.loads(resp.json()["jsonTemplate"])["Ports"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as ex:
            reason, ports = type(ex).__name__, None
        if ports is None:
            content = {"error": reason, "warnings": [[f"SENSE-O {orch}: isAlias check failed ({reason}).", SENSEO_API_ERROR]]}
            self._store(old, orchestrator=orch, checktype="isalias", checkkey="all", status=ERROR, content=content)
            return
        warnings, pairs = classifyAliases(ports, sitePrefix(self.config, self.sitename))
        status = "WARNING" if warnings else "OK"
        self._store(old, orchestrator=orch, checktype="isalias", checkkey="all", status=status, content={"warnings": warnings, "pairs": pairs})

    def _checkInstances(self, client, uuids, deadline):
        """Store the status of every active instance at the orchestrator, plus the manifest of provisioned ones when due."""
        orch = client.row["orchestrator"]
        stored = {row["checkkey"]: row for row in self._rows(orch, "instance")}
        # Oldest results first, so instances left out by the time budget go first next run.
        for uuid in sorted(uuids, key=lambda uuid: stored[uuid]["updatedate"] if uuid in stored else 0):
            if getUTCnow() >= deadline:
                self.logger.info("SENSE-O %s: time budget used, the remaining instances are checked next run.", orch)
                return
            old = stored.get(uuid)
            status, error, info = _instanceStatus(client.request("GET", f"/instance/{uuid}"))
            content = {**_content(old), "error": error}
            # Keep the last known details while SENSE-O does not answer.
            content["instance"] = info or content.get("instance", {})
            # The manifest changes when the state or the configuration state (STABLE or not) changes.
            changed = status != (old or {}).get("status") or info.get("configState") != _content(old).get("instance", {}).get("configState")
            due = not content.get("manifest") or changed or getUTCnow() - content.get("manifestdate", 0) >= MANIFEST_INTERVAL
            state = status.upper()
            # Only provisioned instances have a manifest; SENSE-O answers HTTP 500 for the others.
            if state.endswith("READY") and not state.startswith("CANCEL") and due and getUTCnow() < deadline:
                content.update(_manifest(client, uuid))
            self._store(old, orchestrator=orch, checktype="instance", checkkey=uuid, status=status, content=content)

    def _cleanup(self, logins, uuids):
        """Delete results of removed logins and of instances that are no longer active; returns the kept rows."""
        orchs = {row["orchestrator"] for row in logins}
        kept = []
        for row in self.dbI.get("senseomonitor"):
            if row["orchestrator"] in orchs and (row["checktype"] != "instance" or row["checkkey"] in uuids):
                kept.append(row)
            else:
                self.dbI.delete("senseomonitor", [["id", row["id"]]])
        return kept


def execute(config=None, args=None):
    """Main Execute."""
    if not config:
        config = getGitConfig()
    sitename = args[1] if args and len(args) > 1 else getSiteNameFromConfig(config)
    SenseOMonitor(config, sitename).startwork()


if __name__ == "__main__":
    print(
        "WARNING: ONLY FOR DEVELOPMENT!!!!. Number of arguments:",
        len(sys.argv),
        "arguments.",
    )
    print("1st argument has to be sitename which is configured in this frontend")
    print(sys.argv)
    getLoggingObject(logType="StreamLogger", service=COMPONENT)
    execute(args=sys.argv)
