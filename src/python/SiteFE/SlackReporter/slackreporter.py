#!/usr/bin/env python3
"""
SlackReporter posts the outcome of committed deltas and a scheduled site status summary to Slack incoming webhooks.

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2026/12/22
"""

import json
import os
import sys
import time
from urllib.parse import urlparse

import httpx
from SiteFE.SenseOMonitor.senseomonitor import (
    CONN_RE,
    ERROR,
    NOT_FOUND,
    NOT_VISIBLE,
    _instanceStatus,
    _manifest,
    activeInstances,
)
from SiteRMLibs import __version__ as runningVersion
from SiteRMLibs.CustomExceptions import (
    SLACK_REPORT_ERROR,
    IssuesWithAuth,
    WrongInputError,
)
from SiteRMLibs.DefaultParams import (
    SLACK_REPORT_TIMEOUT,
    SLACK_SENSEO_WAIT,
    SUMMARY_STALE_TIMEOUT,
)
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.MainUtilities import (
    decodebase64,
    evaldict,
    getActiveDeltas,
    getDBConn,
    getLoggingObject,
    getSiteNameFromConfig,
    getTempDir,
    getUTCnow,
    getVal,
)
from SiteRMLibs.SenseOClient import HTTP_TIMEOUT, SenseOClient
from SiteRMLibs.Warnings import Warnings

COMPONENT = "SlackReporter"
TABLE = "slackreports"
MAX_TRIES = 5
# Daemonizer aborts a run after 180 s; no new SENSE-O request starts after this many seconds.
TIME_BUDGET = 90
# Slack rejects section texts over 3000 characters.
TEXT_LIMIT = 2900
SUMMARY_STATES = ("OK", "WARNING", "FAILED")
HEADLINES = {
    "SUCCESS": "Provisioned",
    "FAILED": "Provisioning failed",
    "RELEASED": "Released",
    "RELEASE FAILED": "Release failed",
    "TIMEOUT": f"No final state {SLACK_REPORT_TIMEOUT // 60} min after commit",
    "UNKNOWN": "Delta no longer in SiteRM",
}


def _env(name):
    """Return a setting from the environment without surrounding quotes, which the env file needs for values with spaces."""
    return os.environ.get(name, "").strip().strip("\"'").strip()


def _isHttps(url):
    """Return True for an https:// URL with a host name."""
    parsed = urlparse(url)
    return parsed.scheme == "https" and bool(parsed.hostname)


def webhookURL(kind):
    """Return the webhook URL for 'delta' or 'summary' reports, or '' when unset or not https."""
    url = _env("SLACK_WEBHOOK_URL")
    if kind == "summary":
        url = _env("SLACK_SUMMARY_WEBHOOK_URL") or url
    return url if _isHttps(url) else ""


def sendStates(value):
    """Parse SLACK_SUMMARY_SEND; returns (states to send, unknown entries). Empty means every state."""
    items = [item.strip().upper() for item in value.split(",") if item.strip()]
    if not items:
        return set(SUMMARY_STATES), []
    return {item for item in items if item in SUMMARY_STATES}, [item for item in items if item not in SUMMARY_STATES]


def notifyStateChange(dbI, newState, delta, logger):
    """Queue a Slack report when a delta is committed; SlackReporter sends it once provisioning ends."""
    if newState != "committed" or not webhookURL("delta"):
        return
    try:
        # A forcecommit of a delta that is still watched must not queue a second report.
        if dbI.get(TABLE, search=[["kind", "delta"], ["reportkey", delta["uid"]], ["status", "pending"]], limit=1):
            return
        now = getUTCnow()
        dbI.insert(TABLE, [{"kind": "delta", "reportkey": delta["uid"], "status": "pending", "tries": 0, "content": {}, "insertdate": now, "updatedate": now}])
    except Exception:
        logger.exception("Could not queue the Slack report for delta %s", delta.get("uid"))


def _deltaText(value):
    """Return one part of a delta as text; it may be stored base64 encoded."""
    if not value or CONN_RE.search(value):
        return value or ""
    try:
        return decodebase64(value).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return value


def deltaInstances(content):
    """Return (added, reduced): sorted instance UUIDs in the addition and in the reduction of a delta."""
    found = []
    for key in ("addition", "reduction"):
        found.append(sorted({uuid.lower() for uuid in CONN_RE.findall(_deltaText(content.get(key)))}))
    return found[0], found[1]


def endpoints(output, uuid):
    """Return the ports SiteRM provisions for one instance, from the active deltas (vsw and rst)."""
    ports = []
    for section in ("vsw", "rst"):
        for conn, hosts in output.get(section, {}).items():
            match = CONN_RE.search(str(conn))
            if not match or match[1].lower() != uuid or not isinstance(hosts, dict):
                continue
            for host, hostports in hosts.items():
                if host == "_params" or not isinstance(hostports, dict):
                    continue
                for port, entry in hostports.items():
                    if port == "_params" or not isinstance(entry, dict):
                        continue
                    addrs = entry.get("hasNetworkAddress", {})
                    service = entry.get("hasService", {})
                    ports.append(
                        {
                            "host": host,
                            "port": port,
                            "status": entry.get("_params", {}).get("networkstatus", ""),
                            "vlan": entry.get("hasLabel", {}).get("value", ""),
                            "ips": [addrs[key]["value"] for key in ("ipv4-address", "ipv6-address") if isinstance(addrs.get(key), dict) and addrs[key].get("value")],
                            "bw": f"{service['reservableCapacity']} {service.get('unit', '')}".strip() if "reservableCapacity" in service else "",
                        }
                    )
    return ports


def _errorText(value):
    """Return the delta error column as one line of text."""
    try:
        value = evaldict(value)
    except WrongInputError:
        pass  # plain text error, shown as is
    return " ".join(json.dumps(value, default=str).split()) if isinstance(value, (dict, list)) else str(value or "")


def deltaOutcome(delta, output, now, commitdate):  # pylint: disable=too-many-return-statements
    """Return (outcome, ports, error) of a committed delta; outcome is '' while provisioning still runs."""
    if not delta:
        return "UNKNOWN", [], "The delta is no longer in the SiteRM database."
    added, reduced = deltaInstances(evaldict(delta["content"]))
    ports = [port for uuid in added for port in endpoints(output, uuid)]
    if delta["state"] == "failed":
        return ("FAILED" if added else "RELEASE FAILED"), ports, _errorText(delta.get("error"))
    if delta["state"] == "activated":
        if added:
            states = [port["status"] for port in ports]
            errors = [f"{port['host']} {port['port']}: {port['status']}" for port in ports if port["status"].endswith("-error")]
            if errors:
                return "FAILED", ports, "; ".join(errors)
            # Every port must report: a port without a state is a host or switch that has not applied it yet.
            if states and all(state == "activated" for state in states):
                return "SUCCESS", ports, ""
        elif not set(reduced) & set(activeInstances(output)):
            return "RELEASED", [], ""
    if now - commitdate >= SLACK_REPORT_TIMEOUT:
        return "TIMEOUT", ports, f"Delta state {delta['state']}; ports without a final state are listed below."
    return "", ports, ""


def requester(dbI, deltaid):
    """Return 'Full Name <email>, organization' of the delta submitter from the SENSE-O request headers, or the API user."""
    rows = dbI.get("deltasusertracking", search=[["deltaid", deltaid]], orderby=["insertdate", "ASC"], limit=20)
    row = next((item for item in rows if item.get("useraction") == "submit"), rows[0] if rows else None)
    if not row:
        return ""
    try:
        info = evaldict(row.get("otherinfo"))
    except WrongInputError:
        info = {}
    name = info.get("sense-request-fullname", "")
    email = info.get("sense-request-email", "")
    who = f"{name} <{email}>" if name and email else name or email or row.get("username", "")
    org = info.get("sense-request-organization", "")
    return f"{who}, {org}" if org else who


def senseoFinal(info):
    """Return True once SENSE-O reports a final instance state (READY or FAILED)."""
    status = str((info or {}).get("status", "")).upper()
    return status.endswith("READY") or "FAILED" in status


def senseoInstance(dbI, http, logins, uuid, logger):
    """Return the SENSE-O status, instance details and (once provisioned) the all-hops manifest of an instance; {} if no orchestrator knows it."""
    for row in logins:
        try:
            client = SenseOClient(dbI, row, http)
            status, _error, info = _instanceStatus(client.request("GET", f"/instance/{uuid}"))
            if status in (NOT_FOUND, NOT_VISIBLE, ERROR):
                continue
            out = {"orchestrator": row["orchestrator"], "status": status, "instance": info}
            state = status.upper()
            # SENSE-O answers HTTP 500 for the manifest of an instance that is not provisioned.
            if state.endswith("READY") and not state.startswith("CANCEL"):
                out.update(_manifest(client, uuid))
            return out
        except (IssuesWithAuth, httpx.HTTPError) as ex:
            logger.warning("SENSE-O %s lookup of instance %s failed: %s", row["orchestrator"], uuid, type(ex).__name__)
    return {}


def cachedInstance(dbI, uuid):
    """Return the last SenseOMonitor result for an instance in the senseoInstance format, or {}."""
    for row in dbI.get("senseomonitor", search=[["checktype", "instance"], ["checkkey", uuid]]):
        content = row["content"] if isinstance(row.get("content"), dict) else {}
        if row["status"] not in (NOT_FOUND, NOT_VISIBLE, ERROR):
            return {"orchestrator": row["orchestrator"], "status": row["status"], "instance": content.get("instance", {}), "manifest": content.get("manifest")}
    return {}


def _esc(text):
    """Escape text for Slack mrkdwn."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _time(timestamp):
    """Return a unix time as 'YYYY-MM-DD HH:MM UTC'."""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(timestamp))


def _section(title, lines):
    """Return a Block Kit section with a bold title, cut to Slack's size limit."""
    text = f"*{title}*\n" + "\n".join(lines)
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT] + "\n..."
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _message(headline, sections):
    """Return a Slack webhook payload: a header, sections with lines, and a plain text fallback."""
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": headline[:150]}}]
    blocks += [_section(title, lines) for title, lines in sections if lines]
    return {"text": headline, "blocks": blocks}


def _portLine(port):
    """Return one SiteRM port of an instance as a message line."""
    parts = [f"VLAN {port['vlan']}"] if port["vlan"] != "" else []
    parts += port["ips"] + ([port["bw"]] if port["bw"] else [])
    details = f" ({_esc(', '.join(str(part) for part in parts))})" if parts else ""
    return f"`{_esc(port['host'])}` `{_esc(port['port'])}`{details}: {_esc(port['status'] or 'no state reported')}"


def _value(item, key):
    """Return a manifest field, or '' for an unresolved template placeholder such as ?vlan?."""
    value = str(item.get(key) or "")
    return "" if value.startswith("?") and value.endswith("?") else value


def _hops(manifest):
    """Return the ports of an all-hops manifest as message lines: site, node, port, VLAN and attached hosts."""
    lines = []
    for item in (manifest or {}).get("Ports", []) if isinstance(manifest, dict) else []:
        if not isinstance(item, dict):
            continue
        where = " / ".join(part for part in (_value(item, "Site"), _value(item, "Node"), _value(item, "Name") or _value(item, "Port")) if part)
        line = f"{_esc(where)} VLAN {_esc(_value(item, 'Vlan'))}" if _value(item, "Vlan") else _esc(where)
        for host in item.get("Host", []) if isinstance(item.get("Host"), list) else []:
            if isinstance(host, dict):
                names = " ".join(part for part in (_value(host, "Name"), _value(host, "Interface"), _value(host, "IPv4"), _value(host, "IPv6")) if part)
                line += f"; host {_esc(names)}" if names else ""
        if line:
            lines.append(line)
    return lines


def deltaMessage(sitename, deltaid, commitdate, content):
    """Return the Slack payload for the outcome of one committed delta."""
    outcome = content["outcome"]
    senseo = content.get("senseo") or {}
    info = senseo.get("instance") or {}
    headline = f"SiteRM {sitename}: {HEADLINES[outcome]}"
    instances = ", ".join(content.get("instances", [])) or "unknown"
    facts = [
        f"*Instance:* `{instances}`" + (f" ({_esc(info['alias'])})" if info.get("alias") else ""),
        f"*Delta:* `{_esc(deltaid)}`",
        f"*Requested by:* {_esc(content.get('requester') or 'unknown')}",
        f"*Committed:* {_time(commitdate)}, final state after {max(0, content['finaldate'] - commitdate) // 60} min",
    ]
    if senseo.get("status"):
        owner = f", owner {_esc(info['owner'])}" if info.get("owner") else ""
        facts.append(f"*SENSE-O {_esc(senseo['orchestrator'])}:* {_esc(senseo['status'])}{owner}")
    hops = _hops(senseo.get("manifest"))
    request = [f"```{_esc(json.dumps(info['request'], sort_keys=True)[:1500])}```"] if info.get("request") else []
    sections = [
        ("Details", facts),
        ("Error", [f"```{_esc(content['error'][:2000])}```"] if content.get("error") else []),
        ("SiteRM ports", [_portLine(port) for port in content.get("ports", [])]),
        (f"Path from SENSE-O manifest, {len(hops)} ports", hops),
        ("Request", request),
    ]
    payload = _message(headline, sections)
    payload["text"] = f"{headline}: instance {instances}"
    return payload


def sendWebhook(http, url, payload):
    """POST a payload to a Slack webhook; returns '' on success or a short reason that never contains the URL."""
    if not url:
        return "webhook not configured"
    try:
        resp = http.post(url, json=payload)
    except httpx.HTTPError as ex:
        return type(ex).__name__
    return "" if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code} {' '.join(resp.text.split())[:100]}"


def _cronField(field, value, low, high):
    """Return True if value matches one cron field: *, n, a-b, lists, and /step on any of them."""
    for part in field.split(","):
        rng, _, step = part.partition("/")
        step = int(step) if step else 1
        if rng == "*":
            start, end = low, high
        elif "-" in rng:
            start, end = (int(item) for item in rng.split("-", 1))
        else:
            start = int(rng)
            end = high if step > 1 else start
        if step < 1 or not low <= start <= end <= high:
            raise ValueError(f"'{part}' is outside {low}-{high}")
        if start <= value <= end and (value - start) % step == 0:
            return True
    return False


def cronMatch(expr, timestamp):
    """Return True if the UTC minute of timestamp matches a 5-field cron expression (minute hour day month weekday)."""
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("expected 5 fields: minute hour day-of-month month day-of-week")
    tm = time.gmtime(timestamp)
    weekday = (tm.tm_wday + 1) % 7  # cron counts from Sunday = 0 (7 is Sunday too)
    timeOk = all([_cronField(fields[0], tm.tm_min, 0, 59), _cronField(fields[1], tm.tm_hour, 0, 23), _cronField(fields[3], tm.tm_mon, 1, 12)])
    domOk = _cronField(fields[2], tm.tm_mday, 1, 31)
    dowOk = _cronField(fields[4], weekday, 0, 7) or (weekday == 0 and _cronField(fields[4], 7, 0, 7))
    # Standard cron: when both day fields are restricted, either one matching is enough.
    if fields[2].startswith("*") or fields[4].startswith("*"):
        return timeOk and domOk and dowOk
    return timeOk and (domOk or dowOk)


def probeStatus(name, now):
    """Return (status, detail) of the last siterm-liveness or siterm-readiness probe run, read the way /api/<name> reads it."""
    base = f"{getTempDir()}/siterm-{name}"
    if os.path.exists(f"{base}-disabled"):
        return "disabled", ""
    if not os.path.exists(base):
        return "not run", "no probe result on this Frontend"
    with open(base, "r", encoding="utf-8") as fd:
        code = fd.read().strip()
    return ("ok" if code == "0" else "error"), f"code {code}, {max(0, now - int(os.path.getmtime(base))) // 60} min ago"


def serviceProblems(rows, now):
    """Return (failed, warning) lines for SiteRM services: failed or not reporting, not OK, or another version than the Frontend."""
    failed, warning, versions = [], [], {}
    for row in sorted(rows, key=lambda item: (item["hostname"], item["servicename"])):
        name = f"`{_esc(row['hostname'])}` {_esc(row['servicename'])}"
        state = str(row.get("servicestate", ""))
        exc = _esc(" ".join(str(row.get("exc") or "").split())[:300])
        age = now - int(row["updatedate"])
        if age > SUMMARY_STALE_TIMEOUT:
            failed.append(f"{name}: no state update for {age // 60} min (last state {_esc(state)})")
        elif state == "FAILED":
            failed.append(f"{name} FAILED: {exc}")
        elif state != "OK":
            warning.append(f"{name} {_esc(state)}: {exc}")
        if row.get("version"):
            versions.setdefault(row["hostname"], set()).add(str(row["version"]))
    for host, found in sorted(versions.items()):
        if found != {runningVersion}:
            warning.append(f"`{_esc(host)}` runs {_esc(', '.join(sorted(found)))}, the Frontend runs {runningVersion}")
    return failed, warning


def deltaCounts(dbI, since):
    """Return {outcome: count} of the delta reports finished after since."""
    counts = {}
    for row in dbI.get(TABLE, search=[["kind", "delta"], ["updatedate", ">", since]]):
        outcome = row["content"].get("outcome") if isinstance(row.get("content"), dict) else None
        if outcome:
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def siteSummary(dbI, sitename, output, now, since):
    """Return (overall state, Slack payload) of the site status summary."""
    failed, warning = serviceProblems(dbI.get("servicestates"), now)
    site = []
    for name in ("liveness", "readiness"):
        status, detail = probeStatus(name, now)
        line = f"{name.capitalize()}: {status}" + (f" ({detail})" if detail else "")
        {"error": failed, "disabled": warning}.get(status, site).append(line)
    site.append(f"Active instances: {len(activeInstances(output))}")
    counts = deltaCounts(dbI, since)
    site.append(f"Delta reports since {_time(since)}: " + (", ".join(f"{count} {outcome.lower()}" for outcome, count in sorted(counts.items())) or "none"))
    bad = sum(counts.get(key, 0) for key in ("FAILED", "RELEASE FAILED", "TIMEOUT"))
    if bad:
        warning.append(f"{bad} deltas failed or timed out since {_time(since)}")
    state = "FAILED" if failed else "WARNING" if warning else "OK"
    return state, _message(f"SiteRM {sitename} status: {state}", [("Failures", failed), ("Warnings", warning), (f"Site at {_time(now)}", site)])


class SlackReporter(Warnings):
    """Slack reporter main process; reports its own problems as warnings only."""

    def __init__(self, config, sitename):
        super().__init__()
        self.config = config if config else getGitConfig()
        self.sitename = sitename
        self.logger = getLoggingObject(config=self.config, service=COMPONENT)
        self.dbI = getVal(getDBConn(COMPONENT, self), sitename=self.sitename)
        # Start one minute back, so a schedule matching the minute of a restart is not missed; stored rows prevent a resend.
        self.lastMinute = getUTCnow() // 60 * 60 - 60
        self.deadline = 0
        self.logger.info("====== %s Start Work. Sitename: %s", COMPONENT, self.sitename)

    def refreshthread(self):
        """Call to refresh thread for this specific class and reset parameters"""
        self.config = getGitConfig()

    def startwork(self):
        """Check pending reports, queue a due summary and send ready reports; raises findings as a ServiceWarning."""
        try:
            findings = self._run()
        except Exception as ex:
            self.logger.exception("Slack reporter run failed")
            findings = [(f"Slack reporter run failed: {type(ex).__name__}", SLACK_REPORT_ERROR)]
        # Forget counters of findings that went away, so a finding is raised once it was seen in 5 runs in a row.
        for msg in set(self.warningscounters) - {msg for msg, _ in findings}:
            del self.warningscounters[msg]
        for msg, code in findings:
            self.addWarning(msg, code)
        self.checkAndRaiseWarnings()

    def _run(self):
        """One run; returns the findings."""
        findings = [
            (f"{name} is set but is not an https:// URL, so it is not used.", SLACK_REPORT_ERROR)
            for name in ("SLACK_WEBHOOK_URL", "SLACK_SUMMARY_WEBHOOK_URL")
            if _env(name) and not _isHttps(_env(name))
        ]
        self.deadline = getUTCnow() + TIME_BUDGET
        with httpx.Client(timeout=HTTP_TIMEOUT) as http:
            pending = self.dbI.get(TABLE, search=[["kind", "delta"], ["status", "pending"]], orderby=["insertdate", "ASC"], limit=50)
            if pending:
                output = getActiveDeltas(self)["output"]
                logins = self.dbI.get("senseotokens", orderby=["orchestrator", "asc"])
                for row in pending:
                    try:
                        self._checkDelta(row, output, http, logins)
                    except Exception:
                        self.logger.exception("Slack report of delta %s failed", row["reportkey"])
            findings += self._queueSummary()
            self._send(http)
        errors = self.dbI.get(TABLE, search=[["status", "senderror"], ["updatedate", ">", getUTCnow() - 86400]], orderby=["updatedate", "DESC"], limit=1)
        if errors:
            findings.append((f"Slack reports could not be sent in the last 24 hours (last error: {errors[0]['content'].get('senderror', 'unknown')}).", SLACK_REPORT_ERROR))
        return findings

    def _update(self, row, **values):
        """Update one report row."""
        self.dbI.update(TABLE, [{"id": row["id"], "updatedate": getUTCnow(), **values}])

    def _checkDelta(self, row, output, http, logins):
        """Build the report of a committed delta once provisioning and (up to SLACK_SENSEO_WAIT) SENSE-O reached a final state."""
        content = dict(row["content"] or {})
        now = getUTCnow()
        if not content.get("outcome"):
            delta = next(iter(self.dbI.get("deltas", search=[["uid", row["reportkey"]]], limit=1)), None)
            outcome, ports, error = deltaOutcome(delta, output, now, row["insertdate"])
            if not outcome:
                return
            added, reduced = deltaInstances(evaldict(delta["content"])) if delta else ([], [])
            content.update(outcome=outcome, ports=ports, error=error, instances=added or reduced, finaldate=now, requester=requester(self.dbI, row["reportkey"]))
        # Only the first instance is looked up at SENSE-O; a SENSE-O delta normally carries one.
        uuid = next(iter(content["instances"]), None)
        if uuid and logins and not senseoFinal(content.get("senseo")):
            if now < self.deadline:
                content["senseo"] = senseoInstance(self.dbI, http, logins, uuid, self.logger) or content.get("senseo", {})
            # SENSE-O reaches READY only after every RM is done, so it lags SiteRM; wait a little for it.
            if not senseoFinal(content.get("senseo")) and now - content["finaldate"] < SLACK_SENSEO_WAIT:
                self._update(row, content=content)
                return
        if uuid and not content.get("senseo"):
            content["senseo"] = cachedInstance(self.dbI, uuid)
        content["payload"] = deltaMessage(self.sitename, row["reportkey"], row["insertdate"], content)
        self._update(row, status="ready", content=content)

    def _queueSummary(self):
        """Queue the site summary when SLACK_SUMMARY_SCHEDULE matched a minute since the last run; returns findings."""
        now = getUTCnow() // 60 * 60
        minutes, self.lastMinute = range(self.lastMinute + 60, now + 60, 60), now
        schedule = _env("SLACK_SUMMARY_SCHEDULE")
        if not schedule or not webhookURL("summary"):
            return []
        states, unknown = sendStates(_env("SLACK_SUMMARY_SEND"))
        findings = [(f"SLACK_SUMMARY_SEND has unknown states {', '.join(unknown)}; allowed are {', '.join(SUMMARY_STATES)}.", SLACK_REPORT_ERROR)] if unknown else []
        try:
            due = [minute for minute in minutes if cronMatch(schedule, minute)]
        except ValueError as ex:
            return findings + [(f"SLACK_SUMMARY_SCHEDULE '{schedule}' is not a valid cron expression: {ex}.", SLACK_REPORT_ERROR)]
        if not due or self.dbI.get(TABLE, search=[["kind", "summary"], ["reportkey", str(due[-1])]], limit=1):
            return findings
        last = self.dbI.get(TABLE, search=[["kind", "summary"], ["status", "sent"]], orderby=["insertdate", "DESC"], limit=1)
        since = last[0]["insertdate"] if last else due[-1] - 86400
        state, payload = siteSummary(self.dbI, self.sitename, getActiveDeltas(self)["output"], getUTCnow(), since)
        status = "ready" if state in states else "skipped"
        self.logger.info("Site summary for %s: %s, %s", _time(due[-1]), state, status)
        self.dbI.insert(
            TABLE, [{"kind": "summary", "reportkey": str(due[-1]), "status": status, "tries": 0, "content": {"state": state, "payload": payload}, "insertdate": getUTCnow(), "updatedate": getUTCnow()}]
        )
        return findings

    def _send(self, http):
        """Send ready reports; a failed send is retried after 1, 2, 3 and 4 minutes, then marked senderror."""
        for row in self.dbI.get(TABLE, search=[["status", "ready"]], orderby=["insertdate", "ASC"], limit=20):
            if row["tries"] and getUTCnow() - row["updatedate"] < 60 * row["tries"]:
                continue
            error = sendWebhook(http, webhookURL(row["kind"]), row["content"]["payload"])
            if not error:
                self._update(row, status="sent")
                continue
            tries = row["tries"] + 1
            self.logger.warning("Slack %s report %s not sent (try %s of %s): %s", row["kind"], row["reportkey"], tries, MAX_TRIES, error)
            self._update(row, status="senderror" if tries >= MAX_TRIES else "ready", tries=tries, content={**row["content"], "senderror": error})


def execute(config=None, args=None):
    """Main Execute."""
    if not config:
        config = getGitConfig()
    sitename = args[1] if args and len(args) > 1 else getSiteNameFromConfig(config)
    SlackReporter(config, sitename).startwork()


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
