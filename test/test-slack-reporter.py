# pylint: disable=line-too-long
"""Unit tests for SlackReporter: commit hook, delta outcome, cron schedule, messages, webhook sending and site summary.

Self-contained: uses a temporary SQLite database and a mocked HTTP transport, no SiteFE instance or network.

Run:
    source dev-env.sh
    cd test
    python3 -m unittest test-slack-reporter
"""

import base64
import calendar
import json
import logging
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.ext.compiler import compiles


@compiles(LONGTEXT, "sqlite")
def _longtextSqlite(_type, _compiler, **_kw):
    """Render MySQL LONGTEXT as TEXT on SQLite."""
    return "TEXT"


# pylint: disable=wrong-import-position
from SiteFE.SlackReporter import slackreporter as sr
from SiteRMLibs.DBBackend import dbinterface  # skipcq: FLK-E402
from SiteRMLibs.DBModels import REGISTRY, Base  # skipcq: FLK-E402

UUID = "0a1b2c3d-1111-2222-3333-444455556666"
CONN = f"urn:ogf:network:example.org:2024:conn+{UUID}:vt+l2-policy::Connection"
HOOK = "https://hooks.slack.com/services/T000/B000/secret"
TABLES = ["deltas", "slackreports", "deltasusertracking", "servicestates", "senseomonitor", "senseotokens", "activeDeltas", "intents"]
LOG = logging.getLogger("test-slack-reporter")


def ts(text):
    """Return the unix time of a 'YYYY-mm-dd HH:MM' UTC string."""
    return calendar.timegm(tuple(int(item) for item in text.replace("-", " ").replace(":", " ").split()) + (0, 0, 0, 0))


def activeOutput(*states):
    """Return an activeDeltas output with one vsw instance and one port per state."""
    hosts = {
        f"host{idx}": {f"eth{idx}": {"hasLabel": {"value": 3600}, "hasNetworkAddress": {"ipv4-address": {"value": f"10.0.0.{idx}/24"}}, "_params": {"networkstatus": state}}}
        for idx, state in enumerate(states)
    }
    return {"vsw": {CONN: {**hosts, "_params": {}}}}


class DBCase(unittest.TestCase):  # skipcq: PTC-W0046
    """Fresh SQLite database with the tables the reporter uses."""

    def setUp(self):
        """Create the reporter tables in a temp SQLite file and set the webhook URL."""
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        with mock.patch.dict(os.environ, {"DATABASE_URL": f"sqlite:///{self.tmp.name}/db.sqlite"}):
            self.dbI = dbinterface()
        Base.metadata.create_all(self.dbI.db.engine, tables=[REGISTRY[name].__table__ for name in TABLES])
        self.env = mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": HOOK})
        self.env.start()

    def tearDown(self):
        """Restore the environment and remove the temp directory."""
        self.env.stop()
        self.tmp.cleanup()

    def addDelta(self, state, addition="", reduction="", error=""):
        """Insert a delta row."""
        self.dbI.insert(
            "deltas",
            [
                {
                    "uid": "d1",
                    "insertdate": 1,
                    "updatedate": 1,
                    "state": state,
                    "deltat": "submission",
                    "content": json.dumps({"addition": addition, "reduction": reduction}),
                    "modelid": "m1",
                    "modadd": "added",
                    "error": error,
                }
            ],
        )
        return self.dbI.get("deltas", search=[["uid", "d1"]])[0]


class HookTest(DBCase):
    """notifyStateChange queues one pending report per commit, only with a webhook set."""

    def test_queue_once(self):
        """Two commits of one delta queue one report; other states queue nothing."""
        sr.notifyStateChange(self.dbI, "committed", {"uid": "d1"}, LOG)
        sr.notifyStateChange(self.dbI, "committed", {"uid": "d1"}, LOG)
        sr.notifyStateChange(self.dbI, "activated", {"uid": "d2"}, LOG)
        rows = self.dbI.get("slackreports")
        self.assertEqual([(row["reportkey"], row["status"]) for row in rows], [("d1", "pending")])

    def test_no_webhook(self):
        """Nothing is queued without an https webhook URL."""
        for value in ("", "http://hooks.slack.com/x"):
            with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": value}):
                sr.notifyStateChange(self.dbI, "committed", {"uid": "d1"}, LOG)
        self.assertEqual(self.dbI.get("slackreports"), [])

    def test_db_error_does_not_raise(self):
        """A DB error while queueing is logged, not raised into the commit."""
        broken = SimpleNamespace(get=mock.Mock(side_effect=RuntimeError("db down")))
        with self.assertLogs(LOG, "ERROR"):
            sr.notifyStateChange(broken, "committed", {"uid": "d1"}, LOG)


class OutcomeTest(DBCase):
    """deltaOutcome waits for every port and maps the final states."""

    def test_instances_plain_and_base64(self):
        """Instance UUIDs are found in plain and base64 encoded delta parts."""
        text = f"<{CONN}> a <x> ."
        self.assertEqual(sr.deltaInstances({"addition": text}), ([UUID], []))
        self.assertEqual(sr.deltaInstances({"reduction": base64.b64encode(text.encode()).decode()}), ([], [UUID]))

    def test_states(self):
        """All ports activated is SUCCESS, any error FAILED, missing states wait, then TIMEOUT."""
        delta = self.addDelta("activated", addition=CONN)
        self.assertEqual(sr.deltaOutcome(delta, activeOutput("activated", "activated"), 100, 0)[0], "SUCCESS")
        self.assertEqual(sr.deltaOutcome(delta, activeOutput("activated", ""), 100, 0)[0], "")
        outcome, ports, error = sr.deltaOutcome(delta, activeOutput("activated", "activate-error"), 100, 0)
        self.assertEqual((outcome, len(ports), error), ("FAILED", 2, "host1 eth1: activate-error"))
        self.assertEqual(sr.deltaOutcome(delta, activeOutput("activated", ""), sr.SLACK_REPORT_TIMEOUT, 0)[0], "TIMEOUT")
        self.assertEqual(sr.deltaOutcome(None, {}, 100, 0)[0], "UNKNOWN")

    def test_model_failure(self):
        """A delta that failed the model merge is FAILED with its error text."""
        delta = self.addDelta("failed", addition=CONN, error='{"exception": "VLAN 3600 overlaps"}')
        outcome, _, error = sr.deltaOutcome(delta, {}, 100, 0)
        self.assertEqual(outcome, "FAILED")
        self.assertIn("VLAN 3600 overlaps", error)

    def test_cancel(self):
        """A reduction-only delta is RELEASED once the instance left the active deltas."""
        delta = self.addDelta("activated", reduction=CONN)
        self.assertEqual(sr.deltaOutcome(delta, activeOutput("activated"), 100, 0)[0], "")
        self.assertEqual(sr.deltaOutcome(delta, {}, 100, 0)[0], "RELEASED")

    def test_requester(self):
        """The submit record's SENSE-O headers name the requester; the API user is the fallback."""
        headers = {"sense-request-fullname": "Ann Lee", "sense-request-email": "ann@example.org", "sense-request-organization": "Lab"}
        self.dbI.insert("deltasusertracking", [{"username": "sense-o", "insertdate": 2, "deltaid": "d1", "useraction": "commit", "otherinfo": "{}"}])
        self.assertEqual(sr.requester(self.dbI, "d1"), "sense-o")
        self.dbI.insert("deltasusertracking", [{"username": "sense-o", "insertdate": 1, "deltaid": "d1", "useraction": "submit", "otherinfo": json.dumps(headers)}])
        self.assertEqual(sr.requester(self.dbI, "d1"), "Ann Lee <ann@example.org>, Lab")
        self.assertEqual(sr.requester(self.dbI, "d2"), "")


INTENT = "9f8e7d6c-1111-2222-3333-444455556666"
QOSURI = f"urn:ogf:network:example.org:2024:dtn1:service+hostqos:conn+local+{INTENT}:qos+atlas"


def qosOutput(*states):
    """Return an activeDeltas output with one host QoS class of a local intent on dtn1, one NIC per state."""
    item = {
        "name": "atlas",
        "hasService": {"reservableCapacity": 5000, "maximumCapacity": 10000, "unit": "mbps"},
        "hasNetworkAddress": {"ipv6-prefix-list": {"value": ["2001:db8::/64"]}},
        "_params": {"hoststates": {"dtn1": {f"eth{idx}": state for idx, state in enumerate(states)}} if states else {}},
    }
    return {"hostqos": {QOSURI: {"_params": {}, "dtn1": {"qos": item}}}}


class LocalIntentTest(DBCase):
    """Host QoS and local path deltas from the Intent API are reported as such, not as releases."""

    def addIntent(self, kind="hostqos"):
        """Insert an intents row for INTENT."""
        body = {"kind": "hostqos", "alias": "xrootd", "host": "dtn1", "classes": []} if kind == "hostqos" else {"alias": "l2"}
        resolved = {"host": "dtn1", "schedule": {"start": "2026-12-30T14:00:00Z", "end": None}} if kind == "hostqos" else {"schedule": {"start": "2026-12-30T14:00:00Z", "end": None}}
        row = {"uid": INTENT, "sitename": "T2_TEST", "alias": body["alias"], "author": "admin", "fingerprint": "f", "body": json.dumps(body), "resolved": json.dumps(resolved)}
        row.update({"connids": "[]", "state": "committed", "error": "", "starttime": 0, "endtime": 2**31, "version": 1, "history": "[]", "insertdate": 1, "updatedate": 1})
        self.dbI.insert("intents", [row])

    def test_outcomes(self):
        """Addition waits for the Agent, then SUCCESS; a PATCH is CHANGED; a delete is RELEASED once the class left."""
        add = f"<{QOSURI}> a <x> ."
        self.assertEqual(sr.deltaInstances({"addition": add}), ([f"local+{INTENT}"], []))
        delta = self.addDelta("activated", addition=add)
        self.assertEqual(sr.deltaOutcome(delta, qosOutput(), 100, 0)[0], "")
        outcome, ports, _ = sr.deltaOutcome(delta, qosOutput("activated"), 100, 0)
        self.assertEqual((outcome, ports[0]["class"], ports[0]["ips"], ports[0]["bw"]), ("SUCCESS", "atlas", ["2001:db8::/64"], "commit 5000 max 10000 mbps"))
        self.assertEqual(sr.deltaOutcome(delta, qosOutput("activate-error"), 100, 0)[0], "FAILED")
        self.dbI.update("deltas", [{"uid": "d1", "content": json.dumps({"addition": add, "reduction": add})}])
        self.assertEqual(sr.deltaOutcome(self.dbI.get("deltas")[0], qosOutput("activated"), 100, 0)[0], "CHANGED")
        self.dbI.update("deltas", [{"uid": "d1", "content": json.dumps({"addition": "", "reduction": add})}])
        self.assertEqual(sr.deltaOutcome(self.dbI.get("deltas")[0], qosOutput("activated"), 100, 0)[0], "")
        self.assertEqual(sr.deltaOutcome(self.dbI.get("deltas")[0], {}, 100, 0)[0], "RELEASED")

    def test_future_start_waits(self):
        """A booking that starts after the commit times out SLACK_REPORT_TIMEOUT after its start, not after the commit."""
        delta = self.addDelta("activated", addition=f"<{QOSURI}> a <x> .")
        out = qosOutput()
        out["hostqos"][QOSURI]["_params"]["existsDuring"] = {"start": 7200, "end": 2**31}
        self.assertEqual(sr.deltaOutcome(delta, out, sr.SLACK_REPORT_TIMEOUT, 0)[0], "")
        self.assertEqual(sr.deltaOutcome(delta, out, 7200 + sr.SLACK_REPORT_TIMEOUT, 0)[0], "TIMEOUT")
        path = activeOutput("")
        path["vsw"][CONN]["_params"]["existsDuring"] = {"start": 7200, "end": 2**31}
        pathDelta = {"uid": "d2", "state": "activated", "content": json.dumps({"addition": CONN, "reduction": ""}), "error": ""}
        self.assertEqual(sr.deltaOutcome(pathDelta, path, sr.SLACK_REPORT_TIMEOUT, 0)[0], "")

    def test_unreported_nic_waits(self):
        """A class whose roll-up counts a NIC that never reported is not provisioned, even when every reported NIC is activated."""
        delta = self.addDelta("activated", addition=f"<{QOSURI}> a <x> .")
        out = qosOutput("activated")
        out["hostqos"][QOSURI]["dtn1"]["qos"]["_params"]["networkstatus"] = "activating"
        outcome, ports, _ = sr.deltaOutcome(delta, out, 100, 0)
        self.assertEqual((outcome, [port["status"] for port in ports]), ("", ["activated", ""]))
        self.assertEqual(sr.deltaOutcome(delta, out, sr.SLACK_REPORT_TIMEOUT, 0)[0], "TIMEOUT")

    def test_hostqos_message(self):
        """The message names Host QoS, the intent, its scope and the class per NIC."""
        self.addIntent()
        ids = [f"local+{INTENT}"]
        content = {"outcome": "SUCCESS", "instances": ids, "intent": sr.localIntent(self.dbI, ids), "requester": "admin", "finaldate": 25, "error": ""}
        content["ports"] = sr.endpoints(qosOutput("activated"), ids[0])
        payload = sr.deltaMessage("T2_TEST", "d1", 0, content)
        text = str(payload)
        self.assertEqual(payload["blocks"][0]["text"]["text"], "SiteRM T2_TEST Host QoS: Provisioned")
        for expected in (
            f"*Local intent:* `{INTENT}` (`xrootd`)",
            "*Scope:* host dtn1",
            "2026-12-30T14:00:00Z to no end",
            "after 25 s",
            "*Host QoS classes*",
            "class atlas on `dtn1` `eth0` (2001:db8::/64, commit 5000 max 10000 mbps): activated",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("Instance:", text)

    def test_path_message(self):
        """A local path intent is labelled Local path; a missing intents row still names the uid."""
        self.addIntent("path")
        ids = [f"local+{INTENT}"]
        content = {"outcome": "RELEASED", "instances": ids, "intent": sr.localIntent(self.dbI, ids), "ports": [], "finaldate": 0, "error": ""}
        self.assertEqual(sr.deltaMessage("T2_TEST", "d1", 0, content)["blocks"][0]["text"]["text"], "SiteRM T2_TEST Local path: Released")
        self.assertEqual(sr.localIntent(self.dbI, ["local+00000000-0000-0000-0000-000000000000"]), {"uid": "00000000-0000-0000-0000-000000000000", "kind": ""})
        self.assertEqual(sr.localIntent(self.dbI, [UUID]), {})


class CronTest(unittest.TestCase):
    """cronMatch follows 5-field cron rules in UTC."""

    def test_match(self):
        """Weekday ranges, Sunday as 7, steps, lists and the day-of-month/day-of-week OR rule."""
        monday = ts("2026-12-21 08:00")
        self.assertTrue(sr.cronMatch("0 8 * * 1-5", monday))
        self.assertFalse(sr.cronMatch("0 8 * * 1-5", monday + 60))
        self.assertFalse(sr.cronMatch("0 8 * * 1-5", ts("2026-12-20 08:00")))
        self.assertTrue(sr.cronMatch("0 8 * * 7", ts("2026-12-20 08:00")))
        self.assertTrue(sr.cronMatch("*/15 * * * *", ts("2026-12-21 13:45")))
        self.assertFalse(sr.cronMatch("*/15 * * * *", ts("2026-12-21 13:50")))
        self.assertTrue(sr.cronMatch("30 6,18 * * *", ts("2026-12-21 18:30")))
        # Both day fields restricted: either matches (the 1st, or any Monday).
        self.assertTrue(sr.cronMatch("0 8 1 * 1", monday))
        self.assertTrue(sr.cronMatch("0 8 1 * 1", ts("2027-01-01 08:00")))

    def test_invalid(self):
        """Malformed expressions raise ValueError."""
        for expr in ("0 8 * *", "61 * * * *", "* * * * mon", "*/0 * * * *"):
            with self.assertRaises(ValueError):
                sr.cronMatch(expr, 0)

    def test_send_states(self):
        """SLACK_SUMMARY_SEND defaults to every state and reports unknown entries."""
        self.assertEqual(sr.sendStates(""), ({"OK", "WARNING", "FAILED"}, []))
        self.assertEqual(sr.sendStates("warning, FAILED,bad"), ({"WARNING", "FAILED"}, ["BAD"]))


class SendTest(unittest.TestCase):
    """sendWebhook reports success or a reason without the URL."""

    @staticmethod
    def send(handler):
        """Send through a mocked transport."""
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            return sr.sendWebhook(http, HOOK, {"text": "x"})

    def test_results(self):
        """Success, an HTTP error and a connection error, none showing the URL."""
        self.assertEqual(self.send(lambda req: httpx.Response(200, text="ok")), "")
        self.assertEqual(self.send(lambda req: httpx.Response(404, text="no_service")), "HTTP 404 no_service")

        def boom(req):
            """Fail every request with a connection error."""
            raise httpx.ConnectError(f"cannot reach {req.url}")

        self.assertEqual(self.send(boom), "ConnectError")
        self.assertEqual(sr.sendWebhook(None, "", {}), "webhook not configured")


class MessageTest(unittest.TestCase):
    """deltaMessage shows the instance, requester, ports and SENSE-O path."""

    def test_message(self):
        """The payload has the headline, instance, requester, ports, path and request; placeholders are dropped."""
        content = {
            "outcome": "SUCCESS",
            "instances": [UUID],
            "requester": "Ann <ann@example.org>, Lab",
            "finaldate": 600,
            "error": "",
            "ports": sr.endpoints(activeOutput("activated"), UUID),
            "senseo": {
                "orchestrator": "sense-o.es.net",
                "status": "CREATE - READY",
                "instance": {"alias": "demo", "request": {"service": "dnc"}},
                "manifest": {"Ports": [{"Site": "urn:site", "Node": "sw1", "Name": "Eth1", "Vlan": "3600", "Host": [{"Name": "dtn1", "IPv4": "?ipv4?"}]}]},
            },
        }
        payload = sr.deltaMessage("T2_TEST", "d1", 0, content)
        text = str(payload)
        self.assertEqual(payload["blocks"][0]["text"]["text"], "SiteRM T2_TEST SENSE instance: Provisioned")
        for expected in (
            UUID,
            "(demo)",
            "Ann &lt;ann@example.org&gt;, Lab",
            "after 10 min",
            "`host0` `eth0` (VLAN 3600, 10.0.0.0/24): activated",
            "urn:site / sw1 / Eth1 VLAN 3600; host dtn1",
            "CREATE - READY",
            '"service": "dnc"',
        ):
            self.assertIn(expected, text)
        self.assertNotIn("?ipv4?", text)


class SummaryTest(DBCase):
    """siteSummary ranks stale and failed services first."""

    def addService(self, host, state, age, version=sr.runningVersion):
        """Insert a servicestates row."""
        self.dbI.insert(
            "servicestates",
            [
                {
                    "hostname": host,
                    "servicename": "Agent",
                    "servicestate": state,
                    "runtime": 1,
                    "version": version,
                    "insertdate": 1000 - age,
                    "updatedate": 1000 - age,
                    "exc": "boom\ntrace",
                    "exccode": -1,
                }
            ],
        )

    def summary(self):
        """Return (state, text) of the summary at time 1000."""
        with mock.patch.object(sr, "getTempDir", return_value=self.tmp.name):
            state, payload = sr.siteSummary(self.dbI, "T2_TEST", activeOutput("activated"), 1000, 0)
        return state, str(payload)

    def test_ok(self):
        """Healthy services and no probe results give OK."""
        self.addService("fe", "OK", 10)
        state, text = self.summary()
        self.assertEqual(state, "OK")
        self.assertIn("Liveness: not run", text)
        self.assertIn("Active instances: 1", text)

    def test_warning_and_failed(self):
        """A WARNING service or other version warns; a stale service fails."""
        self.addService("dtn1", "WARNING", 10, version="1.6.5")
        self.assertEqual(self.summary()[0], "WARNING")
        self.addService("dtn2", "OK", sr.SUMMARY_STALE_TIMEOUT + 60)
        state, text = self.summary()
        self.assertEqual(state, "FAILED")
        self.assertIn("`dtn2` Agent: no state update for 16 min", text)
        self.assertIn("`dtn1` runs 1.6.5", text)
        self.assertIn("boom trace", text)

    def test_probe_error(self):
        """A failing readiness probe makes the summary FAILED."""
        with open(os.path.join(self.tmp.name, "siterm-readiness"), "w", encoding="utf-8") as fd:
            fd.write("3")
        self.assertEqual(self.summary()[0], "FAILED")


class ReporterTest(DBCase):
    """SlackReporter builds a delta report, waits for SENSE-O, sends and retries."""

    def setUp(self):
        """SlackReporter without its constructor, on the test database."""
        super().setUp()
        self.rep = sr.SlackReporter.__new__(sr.SlackReporter)
        sr.Warnings.__init__(self.rep)
        self.rep.dbI, self.rep.logger, self.rep.sitename = self.dbI, LOG, "T2_TEST"
        self.rep.lastMinute, self.rep.deadline = 0, 10**10
        self.calls = []

    def http(self, status):
        """Return an HTTP client that records posts and answers with status."""

        def handler(req):
            """Record the request and answer with status."""
            self.calls.append(req)
            return httpx.Response(status)

        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_delta_report_flow(self):
        """Commit, outcome, failed send, backoff and a successful resend."""
        self.addDelta("activated", addition=CONN)
        sr.notifyStateChange(self.dbI, "committed", {"uid": "d1"}, LOG)
        row = self.dbI.get("slackreports")[0]
        self.rep._checkDelta(row, activeOutput("activated"), None, [])  # pylint: disable=protected-access
        row = self.dbI.get("slackreports")[0]
        self.assertEqual((row["status"], row["content"]["outcome"]), ("ready", "SUCCESS"))
        with self.http(500) as http:
            self.rep._send(http)  # pylint: disable=protected-access
        row = self.dbI.get("slackreports")[0]
        self.assertEqual((row["status"], row["tries"]), ("ready", 1))
        # Retried only after a minute; then sent.
        with self.http(200) as http:
            self.rep._send(http)  # pylint: disable=protected-access
            self.dbI.update("slackreports", [{"id": row["id"], "updatedate": 0}])
            self.rep._send(http)  # pylint: disable=protected-access
        self.assertEqual(self.dbI.get("slackreports")[0]["status"], "sent")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(str(self.calls[0].url), HOOK)

    def test_waits_for_senseo(self):
        """The report waits until SENSE-O reaches a final state."""
        self.addDelta("activated", addition=CONN)
        sr.notifyStateChange(self.dbI, "committed", {"uid": "d1"}, LOG)
        answers = [{"orchestrator": "o", "status": "CREATE - COMMITTED"}, {"orchestrator": "o", "status": "CREATE - READY"}]
        with mock.patch.object(sr, "senseoInstance", side_effect=answers):
            for _ in range(2):
                self.rep._checkDelta(self.dbI.get("slackreports")[0], activeOutput("activated"), None, [{"orchestrator": "o"}])  # pylint: disable=protected-access
                if _ == 0:
                    self.assertEqual(self.dbI.get("slackreports")[0]["status"], "pending")
        row = self.dbI.get("slackreports")[0]
        self.assertEqual(row["status"], "ready")
        self.assertIn("CREATE - READY", str(row["content"]["payload"]))

    def test_summary_schedule(self):
        """A due minute queues one summary, filtered by SLACK_SUMMARY_SEND."""
        minute = ts("2026-12-21 08:00")
        self.rep.lastMinute = minute - 60
        # Quoted as in the env file, which bash scripts in the Frontend container source.
        env = {"SLACK_SUMMARY_SCHEDULE": '"0 8 * * *"', "SLACK_SUMMARY_SEND": "WARNING,FAILED"}
        with mock.patch.dict(os.environ, env), mock.patch.object(sr, "getUTCnow", return_value=minute + 20), mock.patch.object(sr, "getTempDir", return_value=self.tmp.name):
            self.assertEqual(self.rep._queueSummary(), [])  # pylint: disable=protected-access
            self.rep.lastMinute = minute - 60
            self.rep._queueSummary()  # pylint: disable=protected-access
        rows = self.dbI.get("slackreports")
        # OK is filtered out by SLACK_SUMMARY_SEND, and the second call does not queue the same minute again.
        self.assertEqual([(row["kind"], row["status"], row["content"]["state"]) for row in rows], [("summary", "skipped", "OK")])

    def test_bad_schedule(self):
        """An invalid SLACK_SUMMARY_SCHEDULE is a finding."""
        with mock.patch.dict(os.environ, {"SLACK_SUMMARY_SCHEDULE": "every day"}):
            findings = self.rep._queueSummary()  # pylint: disable=protected-access
        self.assertEqual(len(findings), 1)
        self.assertIn("not a valid cron expression", findings[0][0])


if __name__ == "__main__":
    unittest.main()
