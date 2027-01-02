#!/usr/bin/env python3
# pylint: disable=C0301
"""
Main Switch class called by all modules.

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2021/12/01
"""

import time

from SiteRMLibs.Backends.Ansible import Switch as Ansible
from SiteRMLibs.Backends.generalFunctions import (
    checkConfig,
    cleanupEmpty,
    getConfigParams,
    getValFromConfig,
    operStatusHealthy,
)
from SiteRMLibs.Backends.NodeInfo import Node
from SiteRMLibs.Backends.Raw import Switch as Raw
from SiteRMLibs.CustomExceptions import (
    SWITCH_CHANNEL_MEMBER_DOWN,
    SWITCH_PORT_NOT_SWITCHPORT,
    SWITCH_PORT_OPER_DOWN,
    NotSupportedArgument,
    PluginException,
)
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.ipaddr import replaceSpecialSymbols
from SiteRMLibs.MainUtilities import (
    evaldict,
    getDBConn,
    getLoggingObject,
    getSiteNameFromConfig,
    getUTCnow,
    jsondumps,
)


class Switch(Node):  # pylint: disable=too-many-instance-attributes
    """Main Switch Class. It will load module based on config"""

    def __init__(self, config, site):
        self.config = config
        self.logger = getLoggingObject(config=self.config, service="SwitchBackends")
        self.site = site
        self.switches = {"output": {}}
        self._ansparamscache = {}
        checkConfig(self.config, self.site)
        self.dbI = getDBConn("Switch", self)[self.site]
        self.warnings = []
        self.output = {
            "switches": {},
            "ports": {},
            "vlans": {},
            "routes": {},
            "lldp": {},
            "info": {},
            "portMapping": {},
            "nametomac": {},
            "mactable": {},
        }
        self.plugin = None
        if self.config[site]["plugin"] == "ansible":
            self.plugin = Ansible(self.config, self.site)
        elif self.config[site]["plugin"] == "raw":
            self.plugin = Raw(self.config, self.site)
        else:
            raise NotSupportedArgument(f"Plugin {self.config[site]['plugin']} is not supported. Contact Support")

    def getWarnings(self):
        """Get Warnings as a list of (message, code) tuples."""
        return self.warnings

    def mainCall(self, stateCall, inputDict, actionState):
        """Main caller function which calls specific state."""
        if stateCall == "activate":
            out = self.activate(inputDict, actionState)  # pylint: disable=no-member
        else:
            raise NotSupportedArgument(f"Unknown State {stateCall}")
        return out

    def _setDefaults(self, switchName):
        """Set Default vals inside output"""
        for key in self.output:
            self.output[key].setdefault(switchName, {})

    def _cleanOutput(self):
        """Clean output"""
        self.warnings = []
        self.output = {
            "switches": {},
            "ports": {},
            "vlans": {},
            "routes": {},
            "lldp": {},
            "info": {},
            "portMapping": {},
            "nametomac": {},
            "mactable": {},
        }

    def deviceUpdate(self, site=None, device=None):
        """Update all devices information."""
        self.logger.info("Forcefully update all device information")
        sitename = getSiteNameFromConfig(self.config)
        if site and sitename != site:
            return
        for dev in self.config.get(sitename, "switch"):
            if device and dev != device:
                continue
            fname = f"{self.config.get(sitename, 'privatedir')}/SwitchWorker/{dev}.update"
            self.logger.info("Set Update flag for device %s %s, %s", dev, sitename, fname)
            success = False
            while not success:
                try:
                    with open(fname, "w", encoding="utf-8") as fd:
                        fd.write(str(getUTCnow()))
                        success = True
                except OSError as ex:
                    self.logger.error("Got OS Error writing %s. %s", fname, ex)
                    time.sleep(1)

    def _delPortFromOut(self, switch, portname):
        """Delete Port from Output"""
        for key in self.output:
            if switch in self.output[key] and portname in self.output[key][switch]:
                del self.output[key][switch][portname]

    @staticmethod
    def _notSwitchport(tmpData):
        """Return True only when device data positively says this is not a switchport."""
        if "switchport" in tmpData:
            return tmpData["switchport"] not in ["yes", True, "true"]
        # "switchport" absent: only trust that as a real answer when the entry
        # carries no other physical-port attributes either (truly empty data).
        return not any(key in tmpData for key in ("operstatus", "lineprotocol", "mtu", "speed", "channel-member"))

    def _getDBOut(self):
        """Get Database output of all switches configs for site"""
        self.switches = {"output": {}}
        tmp = self.dbI.get("switch", search=[["sitename", self.site]])
        for item in tmp:
            self.switches["output"][item["device"]] = evaldict(item["output"])
            self.switches["output"][item["device"]].setdefault("dbinfo", {})
            for key in item:
                if key != "output":
                    self.switches["output"][item["device"]]["dbinfo"][key] = item[key]
        if not self.switches.get("output"):
            self.logger.debug("No switches in database.")

    @staticmethod
    def getSystemValidPortName(port):
        """Get Systematic port name. MRML expects it without spaces"""
        # Spaces from port name are replaced with _
        # Backslashes are replaced with dash
        # Also - mrml does not expect to get string in nml. so need to replace all
        # Inside the output of dictionary
        # Also - sometimes lldp reports multiple quotes for interface name from ansible out
        return replaceSpecialSymbols(port)

    def _getPortMapping(self):
        """Get Port Mapping. Normalizing diff port representations"""
        for key in ["ports", "vlans"]:
            for switch, switchDict in self.output[key].items():
                if switch not in self.switches["output"]:
                    continue
                for portKey in switchDict:
                    self.output["portMapping"].setdefault(switch, {})
                    realportname = switchDict.get(portKey, {}).get("realportname")
                    if not realportname:
                        continue
                    if portKey.startswith("Vlan") and switchDict.get(portKey, {}).get("value", {}):
                        # This is mainly a hack to list all possible options
                        # For vlan to interface mapping. Why? Ansible switches
                        # Return very differently vlans, like Vlan XXXX, VlanXXXX or vlanXXXX
                        # And we need to map this back with correct name to ansible for provisioning
                        vlankey = switchDict[portKey]["value"]
                        self.output["portMapping"][switch][f"Vlan {vlankey}"] = realportname
                        self.output["portMapping"][switch][f"Vlan{vlankey}"] = realportname
                        self.output["portMapping"][switch][f"vlan{vlankey}"] = realportname
                    else:
                        self.output["portMapping"][switch][portKey] = realportname
                        # Virtual ports (e.g. Ethernet23/1-wc411) arrive from the model as their sanitized config name.
                        self.output["portMapping"][switch][self.getSystemValidPortName(portKey)] = realportname
                        self.output["portMapping"][switch][self.getSystemValidPortName(realportname)] = realportname

    def getSwitchPort(self, switchName, portName):
        """Get Switch Port data"""
        return self.output.get("ports", {}).get(switchName, {}).get(portName, {})

    def getSwitchPortName(self, switchName, portName, vlanid=None):
        """Get Switch Port Name"""
        # Get the portName which is uses in Switch
        # as you can see in getSystemValidPortName -
        # Port name from Orchestrator will come modified.
        # We need a way to revert it back to systematic switch port name
        if vlanid:
            netOS = self.plugin.getAnsNetworkOS(switchName)
            if netOS in self.plugin.defVlans:
                return self.plugin.defVlans[netOS] % vlanid
        sysPort = self.output["portMapping"].get(switchName, {}).get(portName, "")
        if not sysPort:
            sysPort = portName
        return sysPort

    def getAnsibleParams(self, switchName):
        """Get additional ansible parameters (ansparams) for a switch.

        The only source is the prepared host_vars file, written by
        ansible-prepare.py from /etc/ansible-conf.yaml (`ansparams` per host) -
        the same values the getfacts playbook and the standalone test-runner
        read. `ansible_params` is deliberately NOT read from the SiteRM git
        config; ansparams live solely in /etc/ansible-conf.yaml.
        """
        if switchName in self._ansparamscache:
            return self._ansparamscache[switchName]
        params = {}
        try:
            hostcfg = self.plugin.getHostConfig(switchName)
            hostans = hostcfg.get("ansparams") if isinstance(hostcfg, dict) else None
            if isinstance(hostans, dict):
                params.update(hostans)
        except Exception as ex:  # noqa: BLE001
            self.logger.debug("Could not read host_vars ansparams for %s: %s", switchName, ex)
        self._ansparamscache[switchName] = params
        return params

    def getAllSwitches(self, switchName=None):
        """Get All Switches"""
        if switchName:
            return [switchName] if switchName in self.output["switches"] else []
        return self.output["switches"].keys()

    def getAllAllowedPorts(self, switchName):
        """Get All Allowed Ports for switch"""
        ports, _, portIgnore = getConfigParams(self.config, switchName, self)
        return ports if not portIgnore else [x for x in ports if x not in portIgnore]

    def getPortMembers(self, switchName, portName):
        """Get Port Members"""
        return self.plugin.getPortMembers(self.switches["output"][switchName], portName)

    def _insertToDB(self, data):
        """Insert to database new switches data"""
        self._getDBOut()
        for switch, vals in data.items():
            if not vals:
                continue
            out = {
                "sitename": self.site,
                "device": switch,
                "updatedate": getUTCnow(),
                "output": jsondumps(vals),
                "error": "{}",
            }
            if switch not in self.switches["output"]:
                out["insertdate"] = getUTCnow()
                self.logger.debug("No switches %s in database. Calling add", switch)
                self.dbI.insert("switch", [out])
            else:
                # Get ID from DB and update
                out["id"] = self.switches["output"][switch]["dbinfo"]["id"]
                self.logger.debug("Update switch %s in database.", switch)
                self.dbI.update("switch", [out])
        self._getDBOut()

    def _insertErrToDB(self, err):
        """Insert Error from switch to database"""
        self._getDBOut()
        for switch, errmsg in err.items():
            out = {
                "sitename": self.site,
                "device": switch,
                "updatedate": getUTCnow(),
                "error": jsondumps(errmsg),
            }
            if switch not in self.switches["output"]:
                out["insertdate"] = getUTCnow()
                out["output"] = "{}"
                self.logger.debug("No switches %s in database. Calling to add error.", switch)
                self.logger.debug("Error: %s", errmsg)
                self.dbI.insert("switch", [out])
            else:
                # Get ID from DB and update
                out["id"] = self.switches["output"][switch]["dbinfo"]["id"]
                data = dict(self.switches["output"][switch])
                data.pop("dbinfo", None)
                out["output"] = jsondumps(data)
                self.logger.debug("Update switch %s in database with error.", switch)
                self.logger.debug("Error: %s", errmsg)
                self.dbI.update("switch", [out])
        # Once updated, inserted. Update var from db
        self._getDBOut()

    def _addyamlInfoToPort(self, switch, portName, defVlans, out):
        """Add Yaml info to specific port"""
        for key, defval in {
            "hostname": "",
            "isAlias": "",
            "vlan_range_list": defVlans,
            "destport": "",
            "capacity": "",
            "granularity": "",
            "availableCapacity": "",
        }.items():
            tmpval = getValFromConfig(self.config, switch, portName, key)
            if not tmpval:
                if defval:
                    out[key] = defval
                continue
            out[key] = tmpval
            if key == "isAlias":
                spltAlias = tmpval.split(":")
                out["isAlias"] = out[key]
                out["destport"] = spltAlias[-1]
                out["hostname"] = spltAlias[-2]

    def _checkPortChannel(self, switch, port, portData):
        """Check if port is part of a port channel"""
        if not portData:
            return
        if portData.get("channel-member", ""):
            self.logger.debug("Port %s%s have channel members: %s", switch, port, portData["channel-member"])
            for member in portData["channel-member"]:
                self.logger.debug("Port %s%s channel member: %s", switch, port, member)
                # Get port data for the channel member
                memberData = self.plugin.getportdata(self.switches["output"][switch], member)
                if not memberData:
                    self.logger.debug("Channel member %s data not found for port %s%s", member, switch, port)
                    continue
                if memberData.get("lineprotocol", "") != "up" or memberData.get("operstatus", "") not in ["up", "connected"]:
                    msg = f"Channel member {member} of port {switch}{port} is not up. Line protocol: {memberData.get('lineprotocol', '')}, Oper status: {memberData.get('operstatus', '')}"
                    self.logger.warning(msg)
                    self.warnings.append((msg, SWITCH_CHANNEL_MEMBER_DOWN))

    def _checkPortOperStatus(self, switch, port, portData):
        """Return True when the port may stay in the model, False to exclude it."""
        if not portData:
            return True
        healthy, operstatus, lineprotocol = operStatusHealthy(portData)
        if healthy:
            return True
        if port in self.config.config["MAIN"].get(switch, {}).get("ports", {}):
            msg = f"Port {switch}{port} is enabled in SiteRM config but operstatus is '{operstatus}' (lineprotocol '{lineprotocol}'); excluded from the model. Expected connected/up."
            self.logger.warning(msg)
            self.warnings.append((msg, SWITCH_PORT_OPER_DOWN))
        return False

    def _mergeYamlAndSwitch(self, switch):
        """Merge yaml and Switch Info. Yaml info overwrites
        any parameter in switch  configuration.
        """
        ports, defVlans, portsIgn = getConfigParams(self.config, switch, self)
        if switch not in self.switches["output"]:
            return
        vlans = self.plugin.getvlans(self.switches["output"][switch])
        for port in list(list(ports) + list(vlans)):
            if port in portsIgn:
                self.logger.debug("Port %s%s ignored. It is under site configuration to ignore this port", switch, port)
                self._delPortFromOut(switch, port)
                continue
            tmpData = self.plugin.getportdata(self.switches["output"][switch], port)
            confPort = self.config.config["MAIN"].get(switch, {}).get("ports", {}).get(port, {})
            if not tmpData and confPort:
                # This port only defined in RM Config (fake switch port)
                self.output["ports"][switch].setdefault(port, confPort)
                continue
            if self._notSwitchport(tmpData) and port not in vlans and not port.lower().startswith("vlan"):
                warning = f"Warning. Port {switch}{port} not added into model. Its status not switchport. Ansible runner returned: {tmpData}."
                self.logger.debug(warning)
                # Only add warning if allports flag is False.
                if not self.config.config["MAIN"].get(switch, {}).get("allports", False):
                    self.warnings.append((warning, SWITCH_PORT_NOT_SWITCHPORT))
                self._delPortFromOut(switch, port)
                continue
            # Exclude non-operational ports/port-channels from the model
            if port not in vlans and not port.lower().startswith("vlan") and not self._checkPortOperStatus(switch, port, tmpData):
                self._delPortFromOut(switch, port)
                continue
            # Do check for port Members
            self._checkPortChannel(switch, port, tmpData)
            if port in vlans:
                tmpData = self.plugin.getvlandata(self.switches["output"][switch], port)
                vlansDict = self.output["vlans"][switch].setdefault(port, tmpData)
                vlansDict["realportname"] = port
                vlansDict["value"] = self.plugin.getVlanKey(port)
                self._addyamlInfoToPort(switch, port, defVlans, vlansDict)
            else:
                portDict = self.output["ports"][switch].setdefault(port, tmpData)
                portDict["realportname"] = port
                self._addyamlInfoToPort(switch, port, defVlans, portDict)
                switchesDict = self.output["switches"][switch].setdefault(port, tmpData)
                switchesDict["realportname"] = port
                self._addyamlInfoToPort(switch, port, defVlans, switchesDict)
        # Add route information and lldp information to output dictionary

        self.output["info"][switch] = self.plugin.getfactvalues(self.switches["output"][switch], "ansible_net_info")
        self.output["routes"][switch]["ipv4"] = self.plugin.getfactvalues(self.switches["output"][switch], "ansible_net_ipv4")
        self.output["routes"][switch]["ipv6"] = self.plugin.getfactvalues(self.switches["output"][switch], "ansible_net_ipv6")
        self.output["lldp"][switch] = self.plugin.getfactvalues(self.switches["output"][switch], "ansible_net_lldp")
        self.output["nametomac"][switch] = self.plugin.nametomac(self.switches["output"][switch], switch)
        self.output["mactable"][switch] = self.plugin.getfactvalues(self.switches["output"][switch], "ansible_net_mactable")

    def getinfo(self):
        """Get info about Network Devices using database."""
        self._getDBOut()
        # Clean and prepare output which is returned to caller
        self._cleanOutput()
        switch = self.config.get(self.site, "switch")
        for switchn in switch:
            self._setDefaults(switchn)
            self._mergeYamlAndSwitch(switchn)
        self.output = cleanupEmpty(self.nodeinfo())
        self._getPortMapping()
        return self.output

    def getinfoNew(self, hosts=None):
        """Get information from network devices."""
        out, err = self.plugin.getFacts(hosts)
        if err:
            self._insertErrToDB(err)
            raise PluginException(f"Failed ANSIBLE Runtime. See Error {err!s}")
        self._insertToDB(out)


def execute(config=None):
    """Main Execute."""
    if not config:
        config = getGitConfig()
    sitename = getSiteNameFromConfig(config)
    switchM = Switch(config, sitename)
    out = switchM.getinfo()
    print(out)


if __name__ == "__main__":
    getLoggingObject(logType="StreamLogger", service="SwitchBackends")
    execute()
