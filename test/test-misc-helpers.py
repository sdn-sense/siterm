"""Regression tests for shared helpers: error codes, warning threshold, DB password, host cert checks, debug validator, BGP monitor, dict helpers.

No SiteFE instance, config, or database required.
"""

import inspect
import logging
import logging.handlers
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from SiteRMLibs import CustomExceptions
from SiteRMLibs.CustomExceptions import (
    BadRequestError,
    NoOptionError,
    NoSectionError,
    OverlapException,
    ServiceWarning,
    WrongInputError,
    exceptionCode,
    exceptionCodes,
)
from SiteRMLibs.DBBackend import buildDatabaseURL, validateDBPassword
from SiteRMLibs.hostcert import HostCertHandler
from SiteRMLibs.MainUtilities import delete, evaldict, getTimeRotLogger, getUTCnow
from SiteRMLibs.Validator import validator
from SiteRMLibs.Warnings import Warnings
from sqlalchemy.engine import make_url

# SiteFE.REST.Debug and bgpmon load the startup config, Git config, DB and auth handler at import; stub them.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
        mock.patch("SiteRMLibs.Auth.AuthHandler"),
    ):
        from SiteFE.BGPMonitoring.bgpmon import BGPMonitoring
        from SiteFE.REST.Debug import getactionkeys
        from SiteRMLibs.GitConfig import GitConfig  # pylint: disable=ungrouped-imports

# pylint: disable=protected-access


class ErrorCodeTest(unittest.TestCase):
    """Error codes are stored and shown in the UI, so they must stay stable and unique (#1000)."""

    def test_pinned_codes(self):
        """A sample of published codes never changes."""
        pinned = {
            OverlapException: -9,
            ServiceWarning: -12,
            BadRequestError: -16,
            NoOptionError: -18,
            CustomExceptions.WrongIPAddress: -36,
            CustomExceptions.SNMP_TIMEOUT: -101,
            CustomExceptions.SWITCH_PORT_NOT_SWITCHPORT: -117,
        }
        for name, code in pinned.items():
            with self.subTest(name=name):
                self.assertEqual(exceptionCode(name), code)

    def test_every_exception_and_sentinel_has_unique_code(self):
        """Each exception class and sentinel string maps to its own code; nothing falls back to -100."""
        excs = [v for v in vars(CustomExceptions).values() if inspect.isclass(v) and issubclass(v, BaseException) and v is not CustomExceptions.ExceptionTemplate]
        sentinels = [v for k, v in vars(CustomExceptions).items() if k.isupper() and isinstance(v, str)]
        seen = {}
        for item in excs + sentinels:
            code = exceptionCode(item)
            with self.subTest(item=item):
                self.assertNotEqual(code, -100)
                self.assertNotIn(code, seen, f"{item} shares code {code} with {seen.get(code)}")
            seen[code] = item

    def test_exception_codes_list(self):
        """Unknown and None become -100; duplicates collapse in first-seen order."""
        self.assertEqual(exceptionCode("NOT_A_SENTINEL"), -100)
        self.assertEqual(exceptionCodes([None]), [-100])
        self.assertEqual(exceptionCodes([]), [-100])
        self.assertEqual(exceptionCodes([OverlapException, ValueError, OverlapException]), [-9, -5])


class WarningsTest(unittest.TestCase):
    """Warnings only surface after repeating, and the raised warning carries its codes (#758, #957)."""

    def test_threshold_and_reset(self):
        """Four occurrences stay quiet; the fifth raises ServiceWarning with codes and clears the list."""
        warn = Warnings()
        warn.logger = mock.MagicMock()
        for _ in range(4):
            warn.addWarning("port down", "SWITCH_PORT_OPER_DOWN")
            warn.checkAndRaiseWarnings()
        warn.addWarning("port down", "SWITCH_PORT_OPER_DOWN")
        with self.assertRaises(ServiceWarning) as ctx:
            warn.checkAndRaiseWarnings()
        self.assertEqual(ctx.exception.codes, ["SWITCH_PORT_OPER_DOWN"])
        self.assertEqual(warn.warnings, [])
        warn.checkAndRaiseWarnings()


class DBPasswordTest(unittest.TestCase):
    """The DB password from the environment file is validated before use (#1006, 124d152)."""

    def test_rejected(self):
        """Empty, template placeholders, whitespace and shell/URL-breaking characters are refused."""
        for password in ("", None, "<REPLACEME>", "Replace_Me", "replace-me", "a b", "tab\tpass", "p'ss", 'p"ss', "a/b", "a;b", "$(x)"):
            with self.subTest(password=password), self.assertRaises(ValueError):
                validateDBPassword(password)

    def test_accepted_and_url_escaped(self):
        """Allowed special characters survive the DB URL round trip."""
        candidate = "Good-Pass_123@#%:!"
        validateDBPassword(candidate)
        env = {"MARIA_DB_PASSWORD": candidate, "MARIA_DB_USER": "siterm", "MARIA_DB_HOST": "db", "MARIA_DB_PORT": "3306", "MARIA_DB_DATABASE": "sitefe"}
        with mock.patch.dict(os.environ, env, clear=True):
            url = make_url(buildDatabaseURL())
        self.assertEqual((url.password, url.host, url.port, url.database), (candidate, "db", 3306, "sitefe"))
        with mock.patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}, clear=True):
            self.assertEqual(buildDatabaseURL(), "sqlite://")


class HostCertChecksTest(unittest.TestCase):
    """Liveness cert checks fail the probe for broken, expired or not-yet-valid certs (#898, #975, 566a9d2)."""

    def test_exit_codes(self):
        """failure -> 2, expired -> 3, not yet valid -> 4, expiring soon -> 0 with a message, healthy -> 0."""
        now = getUTCnow()
        cases = [
            ({"subject": "s", "failure": "key mismatch", "notBefore": now - 10, "notAfter": now + 90 * 86400}, 2),
            ({"subject": "s", "notBefore": now - 10, "notAfter": now - 1}, 3),
            ({"subject": "s", "notBefore": now + 600, "notAfter": now + 90 * 86400}, 4),
            ({"subject": "s", "notBefore": now - 10, "notAfter": now + 86400}, 0),
            ({"subject": "s", "notBefore": now - 10, "notAfter": now + 90 * 86400}, 0),
        ]
        for certinfo, code in cases:
            with self.subTest(certinfo=certinfo):
                self.assertEqual(HostCertHandler.runChecks(certinfo)[0], code)
        self.assertIn("14 days", HostCertHandler.runChecks(cases[3][0])[1])


def _feconfig():
    """GitConfig with only the FE defaults applied."""
    conf = GitConfig.__new__(GitConfig)
    conf.config = {"MAIN": {"general": {"sitename": "T0_TEST"}, "T0_TEST": {"switch": []}}}
    conf.presetFEDefaultConfigs()
    return conf


class DebugValidatorTest(unittest.TestCase):
    """Debug action names and parameters agree across config defaults, REST and validator (d50bb82, 510b137, 417ab34)."""

    @classmethod
    def setUpClass(cls):
        """Load the FE default config once for all debug tests."""
        cls.conf = _feconfig()
        cls.debuggers = cls.conf.config["MAIN"]["debuggers"]

    def _validate(self, request):
        """Run the validator on a copy of the request."""
        return validator(self.conf.config, 7, dict(request))

    def test_every_default_type_known_everywhere(self):
        """Each debugger type in the FE defaults is described by REST and not rejected as unsupported by the validator."""
        self.assertIn("traceroutenet", self.debuggers)
        for dtype in self.debuggers:
            with self.subTest(dtype=dtype):
                keys = getactionkeys(self.conf, dtype)
                self.assertTrue(all(isinstance(val, dict) and "required" in val for val in keys.values()))
                try:
                    self._validate({"type": dtype})
                except BadRequestError as ex:
                    self.assertNotIn("not supported", str(ex))

    def test_traceroute_needs_source(self):
        """traceroute requires a non-empty from_interface or a valid from_ip."""
        with self.assertRaises(BadRequestError):
            self._validate({"type": "traceroute", "ip": "1.1.1.1", "from_interface": "", "from_ip": ""})
        with self.assertRaises(BadRequestError):
            self._validate({"type": "traceroute", "ip": "1.1.1.1", "from_ip": "not-an-ip"})
        out = self._validate({"type": "traceroute", "ip": "1.1.1.1", "from_interface": "eth0"})
        self.assertEqual(out["action"], "traceroute")
        self.assertEqual(self._validate({"type": "traceroutenet", "ip": "2001:db8::1"})["action"], "traceroutenet")

    def test_rapidping_limits(self):
        """rapid-ping accepts an IP with netmask and enforces time, interval and packet size limits (#576, #583)."""
        limits = self.debuggers["rapid-ping"]
        base = {"type": "rapid-ping", "ip": "10.251.87.141/30", "time": 1, "packetsize": 64}
        self._validate(base)
        bad = [{"ip": "%3A%3A1"}, {"time": limits["maxtimeout"] + 1}, {"interval": limits["mininterval"] / 2}, {"packetsize": limits["maxmtu"] + 1}]
        for override in bad:
            with self.subTest(override=override), self.assertRaises(BadRequestError):
                self._validate({**base, **override})

    def test_server_port_and_client_streams(self):
        """Server ports wrap inside the configured range; clients get default streams."""
        srv = self.debuggers["iperf-server"]
        port = self._validate({"type": "iperf-server", "time": 10})["port"]
        self.assertTrue(srv["minport"] <= port < srv["minport"] + srv["maxports"])
        client = self._validate({"type": "iperf-client", "ip": "10.0.0.1", "time": 10, "port": 5201})
        self.assertGreaterEqual(client["streams"], 1)
        with self.assertRaises(BadRequestError):
            self._validate({"type": "iperf-client", "ip": "10.0.0.1", "time": 10, "port": 5201, "streams": "many"})

    def test_unknown_type(self):
        """Unknown and missing types are rejected."""
        for request in ({"type": "traceroute-net", "ip": "1.1.1.1"}, {}):
            with self.subTest(request=request), self.assertRaises(BadRequestError):
                self._validate(request)


def _fakeconfig(values):
    """Config whose get raises NoSectionError/NoOptionError like GitConfig."""

    def _get(section, option):
        """Return the option or raise like GitConfig.get."""
        if section not in values:
            raise NoSectionError(section)
        if option not in values[section]:
            raise NoOptionError(option)
        return values[section][option]

    return SimpleNamespace(get=_get)


class BGPMonitorTest(unittest.TestCase):
    """BGP monitoring matches active SENSE peers to device peers and reads its site config (37b9e67, 9aab8bd)."""

    def test_bare_ip(self):
        """CIDR and bare forms of one address compare equal."""
        self.assertEqual(BGPMonitoring._bareIP("2001:0db8::0001/64"), "2001:db8:0:0:0:0:0:1")
        self.assertEqual(BGPMonitoring._bareIP("2001:db8::1"), BGPMonitoring._bareIP("2001:0db8:0:0:0:0:0:1/127"))
        self.assertEqual(BGPMonitoring._bareIP("10.0.0.1/31"), "10.0.0.1")
        self.assertIsNone(BGPMonitoring._bareIP(""))
        self.assertIsNone(BGPMonitoring._bareIP(None))

    def test_peers_from_routes_and_tagging(self):
        """nextHop values (with mask) tag the matching device peers; other peers are kept untagged."""
        routes = {"hasRoute": {"r1": {"nextHop": {"ipv4-address": {"value": "10.0.0.1/31"}}}, "r2": {"nextHop": {"ipv6-address": {"value": "2001:db8::1/64"}}}, "r3": {}}}
        peers = BGPMonitoring._peerAddrsFromRoutes(routes)
        self.assertEqual(peers, {"10.0.0.1", "2001:db8:0:0:0:0:0:1"})
        summary = {"vrf": "default", "peers": [{"peer": "10.0.0.1"}, {"peer": "2001:DB8::1"}, {"peer": "10.9.9.9"}]}
        tagged = BGPMonitoring._tagSensePeers(summary, peers)
        self.assertEqual([p["sense"] for p in tagged["peers"]], [True, True, False])
        self.assertNotIn("sense", summary["peers"][0])

    def test_config_reads(self):
        """BGP is on when private_asn is set (rst options are not required); rsts_enabled picks address families."""
        mon = BGPMonitoring.__new__(BGPMonitoring)
        mon.config = _fakeconfig({"sw1": {"private_asn": 65000}, "sw2": {}, "v6": {"rsts_enabled": "ipv6"}, "both": {"rsts_enabled": "ipv4,ipv6"}, "junk": {"rsts_enabled": "ipv4,foo,"}})
        self.assertTrue(mon._isBgpEnabled("sw1"))
        self.assertFalse(mon._isBgpEnabled("sw2"))
        self.assertFalse(mon._isBgpEnabled("missing"))
        expected = {"v6": "ipv6", "both": "both", "junk": "ipv4", "sw2": "both", "missing": "both"}
        for host, afi in expected.items():
            with self.subTest(host=host):
                self.assertEqual(mon._getConfiguredAfis(host), afi)


class LogFileTest(unittest.TestCase):
    """A log file the process cannot open must not break the caller (FE API runs as apache, daemons as root)."""

    def test_unwritable_log_file_falls_back(self):
        """An existing read-only log file gives a console logger instead of PermissionError."""
        with tempfile.TemporaryDirectory() as logdir:
            os.makedirs(os.path.join(logdir, "UnwritableLogTest"))
            logfile = os.path.join(logdir, "UnwritableLogTest", "api.log")
            with open(logfile, "w", encoding="utf-8"):
                pass
            os.chmod(logfile, 0o444)
            try:
                with mock.patch("builtins.print"):
                    logger = getTimeRotLogger(logFile=f"{logdir}/UnwritableLogTest/", service="UnwritableLogTest")
            finally:
                os.chmod(logfile, 0o644)
            self.assertTrue(logger.handlers)
            self.assertFalse(any(isinstance(h, logging.handlers.TimedRotatingFileHandler) for h in logger.handlers))
            for handler in list(logger.handlers):
                logger.removeHandler(handler)


class DictHelpersTest(unittest.TestCase):
    """delete and evaldict tolerate missing or empty input."""

    def test_delete_list_and_present_key(self):
        """delete returns a copy without the item and leaves the input untouched; bad types raise."""
        src = ["a", "b"]
        self.assertEqual(delete(src, "a"), ["b"])
        self.assertEqual(delete(src, "zz"), ["a", "b"])
        self.assertEqual(src, ["a", "b"])
        self.assertEqual(delete({"a": 1, "b": 2}, "a"), {"b": 2})
        with self.assertRaises(WrongInputError):
            delete("text", "t")

    def test_delete_missing_dict_key(self):
        """Deleting a missing dict key returns an unchanged copy."""
        self.assertEqual(delete({"a": 1}, "b"), {"a": 1})

    def test_evaldict(self):
        """JSON str/bytes parse, empty and None give {}, dicts pass through, bad JSON raises WrongInputError (#119, #278)."""
        self.assertEqual(evaldict('{"a": 1}'), {"a": 1})
        self.assertEqual(evaldict(b'{"a": 1}'), {"a": 1})
        self.assertEqual(evaldict({"a": 1}), {"a": 1})
        self.assertEqual(evaldict(""), {})
        self.assertEqual(evaldict(None), {})
        with self.assertRaises(WrongInputError):
            evaldict("{bad")


if __name__ == "__main__":
    unittest.main()
