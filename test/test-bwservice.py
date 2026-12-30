"""Regression tests for SiteRMLibs.BWService bandwidth unit conversion and remaining-capacity math.

No SiteFE instance, config, or database required.
"""

import unittest
from unittest import mock

from SiteRMLibs.BWService import BWService


def _service(vsw=None):
    """BWService with a mock logger and the given active vsw deltas."""
    svc = BWService()
    svc.logger = mock.MagicMock()
    svc.activeDeltas = {"output": {"vsw": vsw or {}}}
    return svc


class ConvertToRateTest(unittest.TestCase):
    """convertToRate turns a delta hasService into (rate, tc unit) (#130, #355)."""

    def test_unit_table(self):
        """bps, mbps and gbps inputs convert to mbit; no capacity and no unit means 0 mbit."""
        cases = [
            ({"reservableCapacity": 2000000000, "unit": "bps"}, (2000, "mbit")),
            ({"reservableCapacity": 1500000, "unit": "bps"}, (1, "mbit")),
            ({"reservableCapacity": 100, "unit": "mbps"}, (100, "mbit")),
            ({"reservableCapacity": 10, "unit": "gbps"}, (10000, "mbit")),
            ({"reservableCapacity": 0.5, "unit": "gbps"}, (500, "mbit")),
            ({}, (0, "mbit")),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(BWService.convertToRate(params), expected)

    def test_unknown_unit_raises(self):
        """An unknown unit is an error, not a silent 0."""
        with self.assertRaisesRegex(Exception, "Unknown input rate"):
            BWService.convertToRate({"reservableCapacity": 10, "unit": "furlongs"})

    # Known bug at HEAD: 500000 bps -> (500, "bit"); 500000 // 1000 is kbit. Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_sub_mbps_bps_unit(self):
        """A sub-Mbps bps request keeps its magnitude: 500000 bps is 500 kbit."""
        self.assertEqual(BWService.convertToRate({"reservableCapacity": 500000, "unit": "bps"}), (500, "kbit"))


class ConvertForBWServiceTest(unittest.TestCase):
    """convertForBWService normalizes a requested minCapacity to Mbps."""

    def test_numeric_units(self):
        """Numeric inputs in each unit convert to Mbps; unknown unit falls back to 100."""
        svc = _service()
        cases = [
            ({"minCapacity": 100, "unit": "mbps"}, 100),
            ({"minCapacity": 10, "unit": "gbps"}, 10000),
            ({"minCapacity": 2000000000, "unit": "bps"}, 2000),
            ({"minCapacity": 5000, "unit": "kbps"}, 5),
            ({"minCapacity": 10, "unit": "parsecs"}, 100),
            ({}, 100),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(svc.convertForBWService(params), expected)

    # Known bug at HEAD: {"minCapacity": "10", "unit": "gbps"} returns "10" repeated 1000 times. Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_string_gbps(self):
        """A string capacity (as in the documented example input) still converts numerically."""
        self.assertEqual(int(_service().convertForBWService({"minCapacity": "10", "unit": "gbps"})), 10000)


class RemainingTest(unittest.TestCase):
    """_calculateRemaining applies the reserve and subtracts active reservations (#958, #447, #663)."""

    def test_reserve_forms(self):
        """0 means nothing reservable, -1 means full speed, "N%" is a share of max bandwidth."""
        svc = _service()
        self.assertEqual(svc._calculateRemaining("sw1", "p1", 100000, 0), 0)  # pylint: disable=protected-access
        self.assertEqual(svc._calculateRemaining("sw1", "p1", 100000, -1), 100000)  # pylint: disable=protected-access
        self.assertEqual(svc._calculateRemaining("sw1", "p1", 100000, "50%"), 50000)  # pylint: disable=protected-access

    def test_subtracts_active_reservations(self):
        """Active vsw reservations on the same device/port are subtracted; other ports are not."""
        vsw = {
            "urn:a": {"sw1": {"p1": {"hasService": {"reservableCapacity": 10, "unit": "gbps", "type": "guaranteedCapped"}}}},
            "urn:b": {"sw1": {"p1": {"hasService": {"reservableCapacity": 5000, "unit": "mbps", "type": "softCapped"}}}},
            "urn:c": {"sw1": {"p2": {"hasService": {"reservableCapacity": 40000, "unit": "mbps", "type": "guaranteedCapped"}}}},
            "urn:d": {"sw2": {"p1": {"hasService": {"reservableCapacity": 40000, "unit": "mbps", "type": "guaranteedCapped"}}}},
            "urn:e": {"sw1": {"p1": {}}},
        }
        svc = _service(vsw)
        self.assertEqual(svc._calculateRemaining("sw1", "p1", 100000, -1), 85000)  # pylint: disable=protected-access
        self.assertEqual(svc._calculateRemaining("sw1", "p1", 100000, -1, subtractGC=True), 90000)  # pylint: disable=protected-access
        self.assertEqual(svc._calculateRemaining("sw1", "p1", 100000, -1, nosubtract=True), 100000)  # pylint: disable=protected-access

    def test_never_negative(self):
        """Over-reservation reports 0 remaining, not a negative value."""
        vsw = {"urn:a": {"sw1": {"p1": {"hasService": {"reservableCapacity": 200, "unit": "gbps", "type": "guaranteedCapped"}}}}}
        self.assertEqual(_service(vsw)._calculateRemaining("sw1", "p1", 100000, "10%"), 0)  # pylint: disable=protected-access


if __name__ == "__main__":
    unittest.main()
