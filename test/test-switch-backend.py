"""Unit tests for the switch backend: Ansible fact parsing, vlan naming, config port merging and port health checks.

No SiteFE instance, config, or database required.
"""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

# Backends.parsers loads the startup config and Git config at import; stub them.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    ):
        from SiteRMLibs.Backends.Ansible import Switch as AnsibleSwitch
        from SiteRMLibs.Backends.generalFunctions import (
            getConfigParams,
            operStatusHealthy,
        )
        from SiteRMLibs.Backends.main import Switch
        from SiteRMLibs.CustomExceptions import (
            SWITCH_CHANNEL_MEMBER_DOWN,
            SWITCH_PORT_NOT_SWITCHPORT,
        )
        from SiteRMLibs.GitConfig import GitConfig

# pylint: disable=protected-access

SW = "sw1"


def _config(main):
    """GitConfig holding only the MAIN section."""
    conf = GitConfig.__new__(GitConfig)
    conf.config = {"MAIN": main}
    return conf


def _facts(interfaces, host=SW):
    """Ansible runner event as stored per device."""
    return {"event_data": {"host": host, "res": {"ansible_facts": {"ansible_net_interfaces": interfaces}}}}


def _ansible(main=None):
    """Ansible plugin with a fake logger and in-memory config."""
    plugin = AnsibleSwitch.__new__(AnsibleSwitch)
    plugin.logger = mock.MagicMock()
    plugin.config = _config(main or {})
    return plugin


def _switch(main, interfaces):
    """main.Switch wired to the Ansible plugin with one device in the output."""
    sw = Switch.__new__(Switch)
    sw.logger = mock.MagicMock()
    sw.config = _config(main)
    sw.plugin = _ansible(main)
    sw.switches = {"output": {SW: _facts(interfaces)}}
    sw._cleanOutput()
    sw._setDefaults(SW)
    return sw


class VlanKeyTest(unittest.TestCase):
    """getVlanKey turns vendor vlan interface names into vlan ids."""

    def test_vlan_names_to_int(self):
        """Vlan/VLAN-/subinterface names on all supported vendors give the vlan id (#154, #356, 8c0d2f5, e47d763, #987, d378067, 3187511, #978, 03459b3)."""
        cases = {
            "Vlan100": 100,
            "Vlan 100": 100,
            "Vlan_100": 100,
            "VLAN-300": 300,
            "Ethernet1.2000": 2000,
            "swp1.20": 20,
            "e4.904": 904,
            "ae0.3615": 3615,
            "ens1f0np0.1798": 1798,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(AnsibleSwitch.getVlanKey(name), expected)

    def test_non_vlan_names_stay_str(self):
        """Names without a vlan id come back unchanged as str (#978, 03459b3)."""
        for name in ["Port-Channel101", "eth0", "VLAN-abc", "Ethernet1/1"]:
            with self.subTest(name=name):
                self.assertEqual(AnsibleSwitch.getVlanKey(name), name)


class VlanPortsTest(unittest.TestCase):
    """Vlan interfaces from facts and the allvlans/all_vlan_range_list filter."""

    INTERFACES: ClassVar[dict] = {"Vlan10": {}, "Vlan11": {}, "br0.20": {"tagged": ["x"]}, "bond0": {"tagged": ["y"]}, "eth0": {}, "eth1": {"tagged": []}}

    def test_getvlanports(self):
        """Vlan* names and tagged subinterfaces are vlan ports; untagged ports are not (#987, d378067)."""
        self.assertEqual(_ansible().getvlanports(_facts(self.INTERFACES)), ["Vlan10", "Vlan11", "br0.20", "bond0"])

    def test_getvlans_filters_by_range(self):
        """With allvlans false only vlans in all_vlan_range_list stay; tagged subinterfaces and non-numeric names are kept (#987, d378067)."""
        plugin = _ansible({SW: {"allvlans": False, "all_vlan_range_list": [10, 20]}})
        self.assertEqual(plugin.getvlans(_facts(self.INTERFACES)), ["Vlan10", "br0.20", "bond0"])

    def test_getvlans_allvlans(self):
        """allvlans true returns every vlan port."""
        plugin = _ansible({SW: {"allvlans": True, "all_vlan_range_list": [10]}})
        self.assertEqual(plugin.getvlans(_facts(self.INTERFACES)), ["Vlan10", "Vlan11", "br0.20", "bond0"])

    def test_getvlans_without_range(self):
        """Missing all_vlan_range_list returns every vlan port instead of none."""
        plugin = _ansible({SW: {"allvlans": False}})
        self.assertEqual(plugin.getvlans(_facts(self.INTERFACES)), ["Vlan10", "Vlan11", "br0.20", "bond0"])


class ReadFactsFileTest(unittest.TestCase):
    """Large facts handed back as a temp file are loaded and removed (4316703)."""

    def setUp(self):
        """Create a temporary directory for facts files."""
        self.tmpdir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.tmpdir.cleanup)
        self.plugin = _ansible()

    def _write(self, content):
        """Write a facts file and return its path."""
        fname = os.path.join(self.tmpdir.name, "ansible_facts_x.json")
        with open(fname, "w", encoding="utf-8") as fd:
            fd.write(content)
        return fname

    def test_valid_json(self):
        """Valid JSON is returned as dict and the file is deleted (4316703)."""
        fname = self._write(json.dumps({"ansible_net_interfaces": {"eth0": {}}}))
        self.assertEqual(self.plugin._readFactsFile(fname), {"ansible_net_interfaces": {"eth0": {}}})
        self.assertFalse(os.path.exists(fname))

    def test_bad_json(self):
        """Broken JSON gives empty facts instead of raising, and the file is still removed (4316703)."""
        fname = self._write("{not json")
        self.assertEqual(self.plugin._readFactsFile(fname), {})
        self.assertFalse(os.path.exists(fname))

    def test_missing_file(self):
        """Missing file gives empty facts (4316703)."""
        self.assertEqual(self.plugin._readFactsFile(os.path.join(self.tmpdir.name, "nope.json")), {})


class ConfigParamsTest(unittest.TestCase):
    """getConfigParams merges device ports (dict_keys) with config ports (dict)."""

    DEVICE: ClassVar[dict] = {"Ethernet1/1": {}, "Ethernet2/1": {}}

    def _params(self, swconf, output=None):
        """Run getConfigParams for the given switch config and device output."""
        cls = SimpleNamespace(switches={"output": {SW: _facts(self.DEVICE)} if output is None else output}, plugin=AnsibleSwitch)
        return getConfigParams(_config({SW: swconf}), SW, cls)

    def test_allports_union(self):
        """allports with config ports gives the union without TypeError on dict_keys + dict (1e9fcde, 9e4b281, #967, #973)."""
        ports, vlanRange, portsIgnore = self._params({"allports": True, "ports": {"Ethernet1/1": {}, "Ethernet9/1": {}}, "vlan_range_list": [5], "ports_ignore": ["Ethernet2/1"]})
        self.assertEqual(sorted(ports), ["Ethernet1/1", "Ethernet2/1", "Ethernet9/1"])
        self.assertEqual(vlanRange, [5])
        self.assertEqual(portsIgnore, ["Ethernet2/1"])

    def test_config_only(self):
        """allports false uses only config ports (#759, #780, 5bbbf81)."""
        ports, _, _ = self._params({"allports": False, "ports": {"Ethernet1/1": {}}})
        self.assertEqual(sorted(ports), ["Ethernet1/1"])

    def test_device_only(self):
        """allports without config ports uses all device ports (#759, #780)."""
        ports, vlanRange, portsIgnore = self._params({"allports": True})
        self.assertEqual(sorted(ports), ["Ethernet1/1", "Ethernet2/1"])
        self.assertEqual((vlanRange, portsIgnore), ("", []))

    def test_switch_missing_from_output(self):
        """Device not yet in the output falls back to config ports (#967, #973)."""
        ports, _, _ = self._params({"allports": True, "ports": {"Ethernet1/1": {}}}, output={})
        self.assertEqual(sorted(ports), ["Ethernet1/1"])


class PortHealthTest(unittest.TestCase):
    """Oper status, switchport detection and port-channel member checks."""

    def test_oper_status(self):
        """notconnect or a down line protocol is unhealthy; missing status counts as healthy (#951, 96f2f68)."""
        cases = [
            ({"operstatus": "notconnect"}, False),
            ({"operstatus": "down"}, False),
            ({"operstatus": "up", "lineprotocol": "down"}, False),
            ({}, True),
            ({"operstatus": ""}, True),
            ({"operstatus": None}, True),
            ({"operstatus": "up"}, True),
            ({"operstatus": "Connected "}, True),
            ({"operstatus": "up", "lineprotocol": "up"}, True),
        ]
        for data, healthy in cases:
            with self.subTest(data=data):
                self.assertEqual(operStatusHealthy(data)[0], healthy)

    def test_not_switchport(self):
        """Only an explicit non-yes switchport or truly empty data means not a switchport (#449, #543, c125c70, 97d0210)."""
        cases = [
            ({}, True),
            ({"switchport": "no"}, True),
            ({"switchport": "yes"}, False),
            ({"switchport": True}, False),
            ({"operstatus": "up"}, False),
            ({"operstatus": "connected"}, False),
            ({"mtu": 9000}, False),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(Switch._notSwitchport(data), expected)

    def test_port_channel_member_down(self):
        """A channel member with line protocol down adds one SWITCH_CHANNEL_MEMBER_DOWN warning; unknown members are skipped (023322a, 06d791d)."""
        interfaces = {
            "Ethernet1": {"operstatus": "up", "lineprotocol": "down"},
            "Ethernet2": {"operstatus": "connected", "lineprotocol": "up"},
        }
        sw = _switch({SW: {}}, interfaces)
        sw._checkPortChannel(SW, "Port-Channel1", {"channel-member": ["Ethernet1", "Ethernet2", "Ethernet9"]})
        self.assertEqual(len(sw.warnings), 1)
        self.assertIn("Ethernet1", sw.warnings[0][0])
        self.assertEqual(sw.warnings[0][1], SWITCH_CHANNEL_MEMBER_DOWN)


class PortMappingVlanTest(unittest.TestCase):
    """_getPortMapping lists every vendor spelling of a vlan interface."""

    def test_vlan_spellings(self):
        """Vlan 3600, Vlan3600 and vlan3600 map to the real name; a vlan without value does not raise (#363, ad789d4)."""
        sw = Switch.__new__(Switch)
        sw.switches = {"output": {SW: {}}}
        vlans = {"Vlan3600": {"realportname": "Vlan3600", "value": 3600}, "Vlan9": {"realportname": "Vlan9"}}
        sw.output = {"ports": {SW: {}}, "vlans": {SW: vlans}, "portMapping": {}}
        sw._getPortMapping()
        for name in ["Vlan 3600", "Vlan3600", "vlan3600"]:
            with self.subTest(name=name):
                self.assertEqual(sw.getSwitchPortName(SW, name), "Vlan3600")
        self.assertEqual(sw.getSwitchPortName(SW, "Vlan9"), "Vlan9")


class MergeYamlAndSwitchTest(unittest.TestCase):
    """_mergeYamlAndSwitch decides which config/device ports reach the model."""

    INTERFACES: ClassVar[dict] = {
        "Ethernet2/1": {"switchport": "no", "operstatus": "up"},
        "Ethernet3/1": {"switchport": "yes", "operstatus": "up"},
        "Ethernet4/1": {"switchport": "yes", "operstatus": "connected"},
    }

    def _merge(self, allports):
        """Run _mergeYamlAndSwitch with allports set and return the switch."""
        main = {
            SW: {
                "allports": allports,
                "allvlans": False,
                "ports": {"Vlan3987": {}, "Ethernet2/1": {}, "Ethernet3/1": {}},
                "vlan_range_list": [3987],
                "all_vlan_range_list": [3987],
                "ports_ignore": ["Ethernet3/1"],
            }
        }
        sw = _switch(main, self.INTERFACES)
        sw._mergeYamlAndSwitch(SW)
        return sw

    @staticmethod
    def _notSwitchportWarnings(sw):
        """Not-switchport warnings recorded on the switch."""
        return [msg for msg, code in sw.warnings if code == SWITCH_PORT_NOT_SWITCHPORT]

    def test_vlan_port_without_data(self):
        """A Vlan port with empty data is kept and gives no not-switchport warning (#449)."""
        sw = self._merge(False)
        self.assertIn("Vlan3987", sw.output["ports"][SW])
        self.assertFalse([msg for msg in self._notSwitchportWarnings(sw) if "Vlan3987" in msg])

    def test_not_switchport_warning_without_allports(self):
        """allports false warns about a configured non-switchport port and drops it (#449, #759, #780)."""
        sw = self._merge(False)
        warnings = self._notSwitchportWarnings(sw)
        self.assertEqual(len(warnings), 1)
        self.assertIn("Ethernet2/1", warnings[0])
        self.assertNotIn("Ethernet2/1", sw.output["ports"][SW])

    def test_not_switchport_warning_suppressed_with_allports(self):
        """allports true drops non-switchports silently and keeps healthy device ports (#759, #780)."""
        sw = self._merge(True)
        self.assertEqual(self._notSwitchportWarnings(sw), [])
        self.assertNotIn("Ethernet2/1", sw.output["ports"][SW])
        self.assertIn("Ethernet4/1", sw.output["ports"][SW])

    def test_ports_ignore(self):
        """ports_ignore removes the port even when it is configured and healthy (#759, #780)."""
        for allports in (False, True):
            with self.subTest(allports=allports):
                sw = self._merge(allports)
                self.assertNotIn("Ethernet3/1", sw.output["ports"][SW])
                self.assertNotIn("Ethernet3/1", sw.output["switches"][SW])


if __name__ == "__main__":
    unittest.main()
