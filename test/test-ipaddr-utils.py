"""Regression tests for SiteRMLibs.ipaddr and MainUtilities helpers (IP formats, str/list input, base64, temp dirs).

No SiteFE instance, config, or database required.
"""

import datetime
import os
import tempfile
import unittest
from unittest import mock

from SiteRMLibs import MainUtilities
from SiteRMLibs.ipaddr import (
    checkOverlap,
    checkoverlap,
    ipOverlap,
    ipVersion,
    normalizedip,
    replaceSpecialSymbols,
    validMRMLName,
)
from SiteRMLibs.MainUtilities import (
    decodebase64,
    encodebase64,
    strtolist,
    timedhourcheck,
)


class IPFormatTest(unittest.TestCase):
    """IPs arrive with or without netmask and in short or long IPv6 form; the model must use one form."""

    def test_normalizedip_ipv6_forms_match(self):
        """Leading zeros and :: compression normalize to the same Java-style string (59bdcc4)."""
        self.assertEqual(normalizedip("2001:0db8::0001/64"), "2001:db8:0:0:0:0:0:1/64")
        self.assertEqual(normalizedip("2001:db8:0:0:0:0:0:1/64"), "2001:db8:0:0:0:0:0:1/64")
        self.assertEqual(normalizedip("2001:DB8::1"), "2001:db8:0:0:0:0:0:1")

    def test_normalizedip_keeps_ipv4_and_odd_input(self):
        """IPv4 is untouched, None does not raise, and multi-slash input comes back as given."""
        self.assertEqual(normalizedip("10.0.0.1"), "10.0.0.1")
        self.assertEqual(normalizedip("10.0.0.1/24"), "10.0.0.1/24")
        self.assertIsNone(normalizedip(None))
        self.assertEqual(normalizedip("a/b/c"), "a/b/c")

    def test_ipversion(self):
        """ipVersion accepts host bits set and an invalid netmask, and returns -1 for garbage."""
        self.assertEqual(ipVersion("10.0.0.1/24"), 4)
        self.assertEqual(ipVersion("2001:db8::1/64"), 6)
        self.assertEqual(ipVersion("10.0.0.1/99"), 4)
        self.assertEqual(ipVersion("not-an-ip"), -1)

    def test_valid_mrml_name(self):
        """IPv6 MRML names use the long form so every IPv6 spelling yields one URN."""
        self.assertEqual(validMRMLName("2001:db8::1/64"), "2001_db8_0_0_0_0_0_1_64")
        self.assertEqual(validMRMLName("2001:0DB8:0000:0000:0000:0000:0000:0001/64"), "2001_db8_0_0_0_0_0_1_64")
        self.assertEqual(validMRMLName("urn:x y"), "urn__x_y")

    def test_replace_special_symbols_roundtrip(self):
        """Reverse replace handles '__' before '_' so ':' is restored (25fb0f6)."""
        encoded = replaceSpecialSymbols("urn:a b/c")
        self.assertEqual(encoded, "urn__a_b-c")
        self.assertEqual(replaceSpecialSymbols(encoded, reverse=True), "urn:a b/c")
        self.assertEqual(replaceSpecialSymbols("urn:ogf:network:'x\""), "urn__ogf__network__x")


class OverlapTest(unittest.TestCase):
    """IP pools come as comma strings or lists; both must check every range (74ab5ef)."""

    def test_comma_string_pool(self):
        """A comma-separated pool string is split into ranges, not iterated per character."""
        self.assertTrue(checkOverlap("10.0.0.0/24,10.1.0.0/24", "10.1.0.5/32", "ipv4"))
        self.assertFalse(checkOverlap("10.0.0.0/24,10.1.0.0/24", "192.168.0.1/32", "ipv4"))

    def test_list_pool_same_as_string(self):
        """List and string pools give the same answer."""
        for pool in (["10.0.0.0/24", "10.1.0.0/24"], "10.0.0.0/24,10.1.0.0/24"):
            self.assertTrue(checkOverlap(pool, "10.0.0.0/25", "ipv4"))

    def test_ipv6_and_two_way(self):
        """Overlap is detected both ways (supernet in subnet and subnet in supernet)."""
        self.assertTrue(ipOverlap("2001:db8::/48", "2001:db8:0:1::/64", "ipv6"))
        self.assertTrue(ipOverlap("2001:db8:0:1::/64", "2001:db8::/48", "ipv6"))
        self.assertFalse(ipOverlap("2001:db8::/48", "2001:db9::/48", "ipv6"))
        self.assertTrue(ipOverlap("10.0.0.1/24", "10.0.0.7/32", "ipv4"))

    def test_empty_values_do_not_overlap(self):
        """Empty or missing values mean no overlap, not a crash."""
        self.assertFalse(ipOverlap("", "10.0.0.1/32", "ipv4"))
        self.assertFalse(ipOverlap("10.0.0.0/24", None, "ipv4"))
        self.assertFalse(checkOverlap([], "10.0.0.1/32", "ipv4"))

    def test_checkoverlap_invalid_is_false(self):
        """The generic network overlap helper returns False on invalid input."""
        self.assertTrue(checkoverlap("10.0.0.0/24", "10.0.0.128/25"))
        self.assertFalse(checkoverlap("bad", "10.0.0.0/8"))


class StrListTest(unittest.TestCase):
    """Config values may be a list or a delimited string."""

    def test_strtolist(self):
        """Lists pass through; strings are split and empty items dropped."""
        self.assertEqual(strtolist(["a", "b"], ","), ["a", "b"])
        self.assertEqual(strtolist("a,b,,c,", ","), ["a", "b", "c"])
        self.assertEqual(strtolist("", ","), [])


class Base64Test(unittest.TestCase):
    """encode/decode accept str and bytes (93997cc)."""

    def test_encode_str_and_bytes(self):
        """str and bytes encode to the same str."""
        self.assertEqual(encodebase64("abc"), "YWJj")
        self.assertEqual(encodebase64(b"abc"), "YWJj")
        self.assertIsInstance(encodebase64("abc"), str)

    def test_decode_returns_bytes(self):
        """Decoding str or bytes returns the original bytes."""
        self.assertEqual(decodebase64("YWJj"), b"abc")
        self.assertEqual(decodebase64(b"YWJj"), b"abc")
        self.assertEqual(decodebase64(encodebase64("x\u00e9y")).decode("utf-8"), "x\u00e9y")

    def test_passthrough_and_errors(self):
        """Empty input and disabled flags pass through; unsupported types raise TypeError."""
        self.assertEqual(encodebase64(""), "")
        self.assertEqual(encodebase64("abc", encodeFlag=False), "abc")
        self.assertEqual(decodebase64("YWJj", decodeFlag=False), "YWJj")
        with self.assertRaises(TypeError):
            encodebase64(5)
        with self.assertRaises(TypeError):
            decodebase64(5)


class TempDirTest(unittest.TestCase):
    """getTempDir and timedhourcheck survive full or broken temp dirs (13b4c58, 4316703)."""

    def setUp(self):
        """Point TMPDIR at a fresh directory and reset the cached choice."""
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        MainUtilities._TEMP_DIR_CACHE.clear()  # pylint: disable=protected-access
        self.addCleanup(MainUtilities._TEMP_DIR_CACHE.clear)  # pylint: disable=protected-access
        patcher = mock.patch.dict(os.environ, {"TMPDIR": self._tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tempdir_skips_unwritable_candidate(self):
        """When the first candidate cannot hold a file, the next writable one is used."""
        real_mkstemp = tempfile.mkstemp

        def fake_mkstemp(*args, **kwargs):
            """Fail for the first candidate directory only."""
            if kwargs.get("dir") == self._tmp.name:
                raise OSError(28, "No space left on device")
            return real_mkstemp(*args, **kwargs)

        with mock.patch("SiteRMLibs.MainUtilities.tempfile.mkstemp", side_effect=fake_mkstemp):
            chosen = MainUtilities.getTempDir()
        self.assertNotEqual(chosen, self._tmp.name)
        self.assertTrue(os.access(chosen, os.W_OK))

    def test_tempdir_cached(self):
        """The resolved directory is reused."""
        self.assertEqual(MainUtilities.getTempDir(), self._tmp.name)
        self.assertEqual(MainUtilities._TEMP_DIR_CACHE["path"], self._tmp.name)  # pylint: disable=protected-access

    def test_timedhourcheck_runs_then_skips(self):
        """First call says run (False); a second call within the hour says skip (True)."""
        self.assertFalse(timedhourcheck("unittest"))
        self.assertTrue(timedhourcheck("unittest"))

    def test_timedhourcheck_old_and_garbage_stamp(self):
        """An expired or unparsable timestamp means run now, not a crash or a permanent skip."""
        lockfile = os.path.join(self._tmp.name, "siterm-timed-lock-unittest")
        old = datetime.datetime.now(datetime.timezone.utc).astimezone() - datetime.timedelta(hours=2)
        with open(lockfile, "w", encoding="utf-8") as fd:
            fd.write(old.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertFalse(timedhourcheck("unittest"))
        with open(lockfile, "w", encoding="utf-8") as fd:
            fd.write("not a timestamp")
        self.assertFalse(timedhourcheck("unittest"))
        self.assertTrue(timedhourcheck("unittest"))


if __name__ == "__main__":
    unittest.main()
