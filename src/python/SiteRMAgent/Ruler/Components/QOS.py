#!/usr/bin/env python3
# pylint: disable=line-too-long
"""
Throughput fairshare calculation:
In SENSE, there can be multiple QoS Requests:
End-to-End Path directly to a single DTN with QOS
L3 Path between Routers - where QoS is requested for an IP Range
(There might be 1 to many servers behind same IP Range)

Scenario 1:
Site uplink is 100gbps, 1 DTN - 100gbps.
If Requested path is End-To-End for 10gbps - SiteRM will create vlan with hard QoS for 10gbps for specific vlan.
Remaining 90gbps will be for any other traffic or default traffic.

Scenario 2:
Site uplink is 10gbps, 1 DTN - 10gbps.
If Requested path is End-To-End for 9gbps - SiteRM will create vlan with hard QoS for 9gbps for specific vlan.
Remaining 1gbps will be for any other traffic or default traffic.

Scenario 3:
Site uplink is 10gbps, 1 DTN - 10gbps.
If Requested path is End-To-End for 10gbps - SiteRM Agent will fail to apply rules and will not add QoS.
It exceeds the requirement, Frontend will not accept the request.

Scenario 4:
Site uplink is 100gbps, 10 DTN - each 10gbps.
Once End-To-End QoS added - all remaining traffic can be fairshared for L3 QoS (L3 Path between Routers).
In this case:
If only 1 new L3 Path requested for 50gbps - Site Uplink is capable. Formula in this case on DTN is:
    TotalDTNSpeed = 10*10 = 100
    Requested = 50gbps
    NewRate = 5gbps/server (5gbps/yeach)
In this case - All Agents (which have that specific IPv6 address) -
will put 5gbps priority for matching ipv6 addresses.

Scenario 5:
Site uplink is 100gbps, 10 DTN - each 10gbps.
Once End-To-End QoS added - all remaining traffic can be fairshared for L3 QoS (L3 Path between Routers).
In this case:
Lets say we have 3 L3 Path requested for diff ranges (1st - 10gbps, 2nd - 20gbps, 3rd - 50gbps).
Site uplink is capable to support that, but DTNs each are limited to 10gbps. Formula in this case on DTN is:
    TotalDTNSpeed = 10*10 = 100
    NewRate1st = 1gbps
    NewRate2nd = 2gbps
    NewRate3rd = 5gbps

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2021/01/20
"""

import filecmp
import glob
import ipaddress
import json
import os
import re
import shutil
import tempfile
from urllib.parse import quote

from SiteRMLibs.CustomExceptions import (
    ConfigException,
    FailedGetDataFromFE,
    FailedInterfaceCommand,
    OverSubscribeException,
)
from SiteRMLibs.ipaddr import getInterfaceSpeed, ipVersion
from SiteRMLibs.MainUtilities import execute as executeCmd
from SiteRMLibs.MainUtilities import externalCommand, getUTCnow

COMPONENT = "QOS"
FIREQOS_CONF = "/etc/firehol/fireqos.conf"
# Maps qos.shaping config value to the FireQOS interface direction keyword.
SHAPING_DIRECTIONS = {"bidirectional": "bidirectional", "ingress": "input", "egress": "output"}
# Host QoS prefixes are local: outgoing traffic matches them as source, incoming as destination.
HOSTQOS_MATCH = {"input": "dst", "output": "src"}
SAFE_URI = re.compile(r"[A-Za-z0-9_.:+/%=-]{1,512}")
# FireQOS writes one state file per interface block: <interface name>.conf with KEY="value" lines.
FIREQOS_STATE = "/var/run/fireqos"
STATE_LINE = re.compile(r"([A-Za-z0-9_]+)=([\"'])(.*)\2")
DEVICE = re.compile(r"[A-Za-z0-9_.:@-]{1,32}")
CLASSID = re.compile(r"[0-9a-f]{1,4}:[0-9a-f]{1,4}")
STAT_KEYS = ("bytes", "packets", "drops", "overlimits", "requeues")


class QOS:  # pylint: disable=too-many-public-methods
    """QOS class to install new limit rules."""

    # pylint: disable=E1101
    def __init__(self):
        self.activeDeltas = {}
        self.activeL2 = []
        self.params = {}
        self.qosPolicy = self.config.get("qos", "policy")
        self._shapingDirection()
        self.qosparams = self.config.get("qos", "qos_params")
        self.classmax = self.config.get("qos", "class_max")
        self.qosTotals = []
        self.qosStop = {}
        self.hostQoS = {}
        self.hostQoSFailed = set()
        self.hostQoSDone = set()
        self.hostQoSLast = []

    @staticmethod
    def fireqosActive():
        """Return interfaces with FireQOS applied. fireqos status without an interface lists them on stdout."""
        out, _err = externalCommand("fireqos status")
        return out.split()

    def qosStopped(self):
        """Return the QoS stop in effect for the site, or an empty dict.
        While stopped, clear FireQOS only if it still has rules applied."""
        try:
            self.qosStop = self.getData(f"/api/{self.sitename}/qosstop")
        except FailedGetDataFromFE as ex:
            self.logger.warning(f"Failed to get QoS stop from FE. Keep previous state. Error: {ex}")
        if int(self.qosStop.get("endtime", 0)) <= getUTCnow():
            if self.qosStop:
                self.logger.info("QoS stop finished. Re-applying QoS rules.")
            self.qosStop = {}
            return self.qosStop
        activeIntfs = self.fireqosActive()
        if activeIntfs:
            self.logger.info(f"QoS is stopped site wide. Clearing FireQOS rules on {activeIntfs}.")
            executeCmd("fireqos clear_all_qos", self.logger)
        return self.qosStop

    def restartQos(self):
        """Restart QOS service"""
        self.logger.info("Restarting fireqos rules")
        executeCmd("fireqos clear_all_qos", self.logger)
        executeCmd("fireqos start", self.logger)

    def getQoSTotals(self):
        """Get Delta information."""
        self.qosTotals = self.getData(f"/api/{self.sitename}/frontend/qosdata")

    def _shapingDirection(self):
        """Return FireQOS direction (bidirectional/input/output) for qos.shaping; raise if invalid."""
        shaping = self.config.get("qos", "shaping", "bidirectional")
        if shaping not in SHAPING_DIRECTIONS:
            raise ConfigException(f"QoS shaping {shaping} is not supported. Use one of {list(SHAPING_DIRECTIONS)}.")
        return SHAPING_DIRECTIONS[shaping]

    def _getvlanlistqos(self):
        """Get vlan qos dict"""
        self.activeL2 = []
        for actkey in ["vsw", "kube", "singleport"]:
            for _key, vals in self.activeDeltas.get("output", {}).get(actkey, {}).items():
                if self.hostname not in vals:
                    continue
                if not self._started(vals):
                    # This resource has not started yet. Continue.
                    continue
                for key, vals1 in vals[self.hostname].items():
                    if not vals1.get("hasLabel", {}).get("value", ""):
                        self.logger.warning("This specific vlan request did not provided vlan id.Ignoring QOS Rules for it")
                        self.logger.warning(f"Resource: {vals1}")
                        continue
                    self.activeL2.append(
                        {
                            "destport": key,
                            "vlan": vals1.get("hasLabel", {}).get("value", ""),
                            "params": vals1.get("hasService", {}),
                        }
                    )

    def getParams(self):
        """Get all params from Host Config"""
        self.logger.info("Getting All Params from config file.")
        self.params = {}
        for interface in self.config.get("agent", "interfaces"):
            params = self.params.setdefault(interface, {})
            params["intf_max"] = int(self.config.get(interface, "bwParams").get("maximumCapacity", getInterfaceSpeed(interface)))
            params["intf_reserve"] = int(self.config.get(interface, "bwParams").get("reservedCapacity", 1000))
            params["nic_rate"], params["vlan_commit"] = params["intf_max"], 0
            # Take out reserved from intf_max
            self.params[interface]["intf_max"] -= self.params[interface]["intf_reserve"]

    def calculateTotalPerInterface(self, useMasterIntf=False):
        """Calculate total allocated per interface (or per master interface)"""
        for intf, intfDict in self.activeNow.items():
            for _, bwDict in intfDict.items():
                self.params.setdefault(bwDict["master_intf"], {})
                self.params[bwDict["master_intf"]].setdefault("total_allocated", 0)
                self.params[bwDict["master_intf"]].setdefault("total_requests", 0)
                rate = self.convertToRate(bwDict["rules"])
                self.params[bwDict["master_intf"]]["total_allocated"] += rate[0]
                self.params[bwDict["master_intf"]]["total_requests"] += 1
                intfKey = bwDict["master_intf"] if useMasterIntf else intf
                self.params[bwDict["master_intf"]].setdefault(intfKey, 0)
                self.params[bwDict["master_intf"]][intfKey] += rate[0]

    def getTotalAvailableForIP(self, ipaddr):
        """Get total Available for specific IP Rangein range"""
        if ipaddr:
            for iprange, thrg in self.qosTotals[0].items():
                if self.networkOverlap(iprange, ipaddr):
                    return thrg
        return None

    @staticmethod
    def reqRatio(nicAvail, totalReq, reqVal):
        """Calculate request Ratio"""
        return (nicAvail * totalReq) / reqVal

    def calculateRSTFairshare(self, reqRules):
        """Calculate L3 RST Fairshare throughput of this node, not yet fitted to the interface."""
        self.getQoSTotals()
        reqRate, _ = self.convertToRate(reqRules["rules"])
        totalRate = None
        for key in ["src_ipv4", "src_ipv6"]:
            totalRate = self.getTotalAvailableForIP(reqRules[key])
            if totalRate:
                break
        if not totalRate:
            return None
        reserved = int(self.params[reqRules["master_intf"]]["intf_reserve"])
        intfMax = self.params[reqRules["master_intf"]]["intf_max"]
        # Formula 1: Find ratio between all servers total capacity
        # (individualRate/totalRates) = ratio, never above 1 even if the Frontend total misses this host
        ratio = min(round(float(intfMax) / float(totalRate), 4), 1)
        # Formula 2: Find individual node fairshare
        # ratio * reqRate = nodeThrgShare
        return {"reqRate": int(ratio * reqRate), "reserved": reserved}

    def _fitToInterface(self, allQoS):
        """Scale down all shares of a master interface if they do not fit, and apply the minimum rate."""
        needed = {}
        for items in allQoS.values():
            needed.setdefault(items["master_intf"], 0)
            needed[items["master_intf"]] += sum(item["reqRate"] for item in items["items"])
        for items in allQoS.values():
            intfMax = self.params[items["master_intf"]]["intf_max"]
            total = needed[items["master_intf"]]
            for item in items["items"]:
                if total > intfMax:
                    item["reqRate"] = self.reqRatio(intfMax, item["reqRate"], total)
                # Min for QoS we use 1Gb/s.
                item["reqRate"] = max(int(item["reqRate"]), 1000)

    @staticmethod
    def addMatchEntry(tmpFD, match, mtype, val):
        """Add match entry for ip"""
        tmpFD.write(f"    {match} {mtype} {val}\n")

    def _calcTotalMax(self, items, slaveIntf):
        """Calculate total Max based on flags in config, never below all committed rates"""
        totalAll = sum(item["reqRate"] for item in items["items"]) + items["reserved"]
        if self.classmax:
            params = self.params[items["master_intf"]]
            total = int(params["intf_max"] * params[slaveIntf] / params["total_allocated"]) + items["reserved"]
            return max(total, totalAll)
        return totalAll

    def _overcommitCheck(self, intf, reqRate, totalRate):
        """Allow QoS Overcommit. Default, yes (return totalRate)
        If allowOvercommit flag defined, then:
          true - means yes (return totalRate)
          false - means no (return reqRate)
        """
        if self.config.has_option(intf, "allowOvercommit"):
            if self.config.getboolean(intf, "allowOvercommit"):
                return totalRate
            return reqRate
        return totalRate

    def prepareQoSFileL3(self, tmpFD, allQoS):  # pylint: disable=too-many-locals
        """Add L3 QoS TC Rules"""
        direction = self._shapingDirection()
        for qosType, mtype in {"input": "src", "output": "dst"}.items():
            if direction not in (qosType, "bidirectional"):
                continue
            for intf, items in allQoS.items():
                # A block on a NIC with host QoS classes, or with classes merged into it, must not cap them at the L3 total.
                nicClasses = [cls for cls in self.hostQoS.get(intf, []) if not cls.get("skip")]
                merged = self._deviceClasses(intf)
                rate = self.params[items["master_intf"]]["nic_rate"] if nicClasses or merged else items["total"]
                tmpFD.write("\n# SENSE L3 Routing Private NS Request\n")
                tmpFD.write(f"interface46 {intf} {intf}-{qosType} {qosType} rate {rate}mbit {self.qosparams}\n")
                # FireQOS takes the first matching class. L3 classes match only the remote side, which can be a host QoS peer;
                # host QoS prefixes never overlap SENSE ranges, so they go first.
                self._hostQoSClasses(tmpFD, qosType, rate, intf)
                if merged:
                    self.hostQoSDone.add(intf)
                for idx, item in enumerate(items["items"]):
                    tmpFD.write(f"  # priority{idx} belongs to {item['uri']} service\n")
                    totalRate = self._overcommitCheck(items["master_intf"], item["reqRate"], items["total"])
                    tmpFD.write(f"  class priority{idx} commit {item['reqRate']}mbit max {totalRate}mbit\n")
                    for key, match in {
                        "dst_ipv4": "match",
                        "dst_ipv6": "match6",
                    }.items():
                        for ipval in item["bwDict"].get(key, []):
                            self.addMatchEntry(tmpFD, match, mtype, ipval)
                default = self._nicDefault(intf) if nicClasses else items["reserved"]
                tmpFD.write("  # Default - all remaining traffic gets mapped to default class\n")
                tmpFD.write(f"  class default commit {default}mbit max {rate}mbit\n")
                tmpFD.write("    match all\n")

    def _calculateQoS(self, tmpFD, useMasterIntf=False):
        """Calculate and Prepare QoS File"""
        self.calculateTotalPerInterface(useMasterIntf)
        allQoS = {}
        for intf, intfDict in self.activeNow.items():
            newThrg = {}
            for uri, bwDict in intfDict.items():
                newThrg = self.calculateRSTFairshare(bwDict)
                if not newThrg:
                    continue
                newThrg["uri"] = uri
                newThrg["bwDict"] = bwDict
                intfKey = bwDict["master_intf"] if useMasterIntf else intf
                allQoS.setdefault(intfKey, {"items": [], "total": 0, "reserved": 0})
                allQoS[intfKey]["reserved"] = newThrg["reserved"]
                allQoS[intfKey]["master_intf"] = bwDict["master_intf"]
                allQoS[intfKey]["items"].append(newThrg)
        self._fitToInterface(allQoS)
        for intf, items in allQoS.items():
            items["total"] = self._calcTotalMax(items, intf)
        if allQoS:
            self.prepareQoSFileL3(tmpFD, allQoS)

    def addRSTQoS(self, tmpFD):
        """BW Requests do not reach Agent. Loop over all RST definitions and
        if any our range is with-in network namespace, we add QoS as defined for RST
        """
        if self.qosPolicy == "privatens":
            self._calculateQoS(tmpFD, useMasterIntf=True)
        elif self.qosPolicy == "hostlevel":
            self._calculateQoS(tmpFD)
        elif self.qosPolicy == "default-not-set":
            self.logger.info("QoS Policy not set in configuration. set one of privatens or hostlevel.")
        else:
            raise ConfigException(f"QoS Policy {self.qosPolicy} is not supported.")

    def addVlanQoS(self, tmpFD):
        """Add Vlan BW Request parameters"""
        self._getvlanlistqos()
        alllines = {}
        counter = 0
        for l2req in self.activeL2:
            interface = l2req["destport"]
            intfLine = f"interface vlan.{l2req['vlan']} {interface}-{l2req['vlan']} {self._shapingDirection()} rate"
            if not l2req["params"]:
                self.logger.info(
                    "This specific vlan request did not provided any QOS. \
                                 Ignoring QOS Rules for it"
                )
                continue
            outrate, outtype = self.convertToRate(l2req["params"])
            if self.params[interface]["intf_max"] - outrate < 0:
                raise OverSubscribeException(f"Node is oversubscribed. Will not modify present QoS Rules. Max Rate: {self.params[interface]['intf_max']} Requested Rate: {outrate}")
            self.params[interface]["intf_max"] -= outrate
            self.params[interface]["vlan_commit"] = self.params[interface].get("vlan_commit", 0) + outrate
            # Get params from request
            reqclass = l2req["params"].get("type", "undefined")
            uri = l2req["params"].get("uri", "undefined")
            outlines = []
            outlines.append(f"# SENSE VLAN {l2req['vlan']} {l2req['destport']} {outrate}{outtype} Class: {reqclass}\n")
            outlines.append(f"# Request: {uri}\n")
            outlines.append("# " + "-" * 80 + "\n")
            # In case it is: guaranteedCapped,softCapped,bestEffort - we add diff class
            if reqclass == "guaranteedCapped":
                outlines.append(f"{intfLine} {outrate}{outtype}\n")
            elif reqclass == "softCapped":
                outlines.append(f"{intfLine} ##REPLACEME##mbit\n")
                outlines.append(f"  class default rate {outrate}{outtype}\n")
                # interface vlan.2074 bond0-2074 bidirectional rate 20gbit
                #   class default commit 100mbit
            elif reqclass == "bestEffort":
                outlines.append(f"{intfLine} ##REPLACEME##mbit\n")
                outlines.append(f"  class default rate {outrate}{outtype}\n")
            else:
                outlines.append(f"{intfLine} {outrate}{outtype}\n")
                outlines.append(f"  class default rate {outrate}{outtype}\n")
            outlines.append("# " + "-" * 80 + "\n\n")
            alllines[counter] = {
                "outlines": outlines,
                "outrate": outrate,
                "destport": interface,
                "outtype": outtype,
                "uri": uri,
                "reqclass": reqclass,
            }
            counter += 1
        # Write everything into file
        for counter, l2req in alllines.items():
            maxintf = self.params[l2req["destport"]]["intf_max"] + l2req["outrate"]
            # In case request is bestEffort, we want it to be lower than softCapped or guaranteedCapped
            # So we check which ones evaluates first 1/10, 1/9, 1/8, 1/7, 1/6, 1/5, 1/4, 1/3, 1/2 (and last one is 1)
            # and take the max
            # Loop via range from 10 to 1
            if l2req["reqclass"] == "bestEffort":
                for i in range(10, 0, -1):
                    maxintf = max(maxintf // i, l2req["outrate"])
                    if maxintf > l2req["outrate"]:
                        break
            for line in l2req["outlines"]:
                line = line.replace("##REPLACEME##", str(maxintf))
                tmpFD.writelines(line)

    def getHostQoS(self):
        """Get the host QoS classes of this host from the Frontend; keep the previous ones when it does not answer."""
        try:
            self.hostQoSLast = self.getData(f"/api/{self.sitename}/frontend/hostqos?hostname={quote(self.hostname)}")
        except FailedGetDataFromFE as ex:
            self.logger.warning(f"Failed to get host QoS classes from FE. Keep previous classes. Error: {ex}")
        return self.hostQoSLast

    def addHostQoS(self):
        """Collect host QoS classes per interface and take their commits out of the interface budget; scale them down and mark them failed when they do not fit."""
        self.hostQoS, self.hostQoSFailed, self.hostQoSDone = {}, set(), set()
        for item in self.getHostQoS():
            # fireqos.conf is sourced by bash as root: write only checked and normalized values.
            try:
                cls = {
                    "uri": str(item["uri"]),
                    "intf": item["intf"],
                    "device": str(item.get("device") or item["intf"]),
                    "commit": int(item["commit"]),
                    "max": int(item["max"]),
                    "state": item.get("state", ""),
                    "prefixes": [str(ipaddress.ip_network(str(prefix), strict=True)) for prefix in item["prefixes"]],
                }
            except (KeyError, TypeError, ValueError) as ex:
                self.logger.warning(f"Ignoring malformed host QoS class from FE: {ex}")
                continue
            if cls["intf"] not in self.params or not SAFE_URI.fullmatch(cls["uri"]) or not DEVICE.fullmatch(cls["device"]) or cls["commit"] <= 0 or not cls["prefixes"]:
                self.logger.warning(f"Ignoring host QoS class {cls['uri']!r} on {cls['intf']!r}: unknown interface, unsafe URI or device, no commit or no prefixes.")
                continue
            if not self._deviceExists(cls["device"]):
                # A missing device would make fireqos start fail for every class on the host; report this class only.
                self.logger.error(f"Host QoS class {cls['uri']} leaves through {cls['device']}, which does not exist on this host. Reporting it failed.")
                cls["skip"] = True
                self.hostQoSFailed.add((cls["uri"], cls["intf"]))
            self.hostQoS.setdefault(cls["intf"], []).append(cls)
        for intf, allClasses in self.hostQoS.items():
            classes = [cls for cls in allClasses if not cls.get("skip")]
            avail, total = self.params[intf]["intf_max"], sum(cls["commit"] for cls in classes)
            if total > avail:
                self.logger.error(f"Host QoS commits {total} Mbit/s do not fit on {intf} ({avail} Mbit/s left). Scaling them down and reporting them failed.")
                for cls in classes:
                    cls["commit"] = max(int(cls["commit"] * max(avail, 0) / total), 1)
                    self.hostQoSFailed.add((cls["uri"], intf))
            self.params[intf]["intf_max"] = max(avail - sum(cls["commit"] for cls in classes), 0)

    @staticmethod
    def _deviceExists(device):
        """Return True when the network device exists on this host."""
        return os.path.exists(f"/sys/class/net/{device}")

    def _deviceClasses(self, device):
        """Return the host QoS classes that leave through device, in the order they are written (hq0, hq1, ...)."""
        return [cls for intf, classes in self.hostQoS.items() for cls in classes if cls.get("device", intf) == device and not cls.get("skip")]

    def _nicDefault(self, intf):
        """Return the default commit of a block on NIC intf: reserve, VLAN commits and commits of its classes on other devices.
        Frames leaving through a VLAN device also pass the NIC qdisc, so their floors must not be taken by NIC classes."""
        params = self.params[intf]
        other = sum(cls["commit"] for cls in self.hostQoS.get(intf, []) if cls.get("device", intf) != intf and not cls.get("skip"))
        return params["intf_reserve"] + params.get("vlan_commit", 0) + other

    def _hostQoSClasses(self, tmpFD, qosType, rate, device):
        """Write the host QoS classes that leave through device into the open FireQOS block."""
        for idx, cls in enumerate(self._deviceClasses(device)):
            tmpFD.write(f"  # hostqos {cls['uri']}\n")
            tmpFD.write(f"  class hq{idx} commit {cls['commit']}mbit max {min(cls['max'], rate)}mbit\n")
            for prefix in cls["prefixes"]:
                self.addMatchEntry(tmpFD, "match6" if ipVersion(prefix) == 6 else "match", HOSTQOS_MATCH[qosType], prefix)

    def addHostQoSBlocks(self, tmpFD):
        """Write one FireQOS block per device and direction for host QoS classes that did not go into an L3 block.
        Classes leaving through a VLAN device are shaped on that device, where frames are not yet 802.1Q-tagged."""
        direction = self._shapingDirection()
        for intf, classes in self.hostQoS.items():
            params = self.params[intf]
            for device in sorted({cls.get("device", intf) for cls in classes if not cls.get("skip")}):
                if device in self.hostQoSDone:
                    continue
                default = self._nicDefault(intf) if device == intf else params["intf_reserve"]
                for qosType in ("input", "output"):
                    if direction not in (qosType, "bidirectional"):
                        continue
                    tmpFD.write("\n# SENSE host QoS\n")
                    tmpFD.write(f"interface46 {device} {device}-{qosType} {qosType} rate {params['nic_rate']}mbit {self.qosparams}\n")
                    self._hostQoSClasses(tmpFD, qosType, params["nic_rate"], device)
                    tmpFD.write("  # Default - all remaining traffic gets mapped to default class\n")
                    tmpFD.write(f"  class default commit {default}mbit max {params['nic_rate']}mbit\n")
                    tmpFD.write("    match all\n")
                self.hostQoSDone.add(device)

    def publishHostQoS(self, applied):
        """Report each host QoS class state to the Frontend when it differs from what the Frontend has."""
        for intf, classes in self.hostQoS.items():
            for cls in classes:
                state = "activated" if applied and (cls["uri"], intf) not in self.hostQoSFailed else "activate-error"
                if state == cls.get("state"):
                    continue
                out = {"uuidtype": "hostqos", "uuid": cls["uri"], "hostname": self.hostname, "hostport": intf, "uuidstate": state}
                self.requestHandler.makeHttpCall("POST", f"/api/{self.sitename}/deltas/{quote(cls['uri'], safe='')}/timestates", data=out, retries=1, raiseEx=False, useragent="Ruler")

    @staticmethod
    def _fireqosState(path):
        """Return the KEY="value" variables of a FireQOS state file; the file is read as text, never sourced."""
        out = {}
        with open(path, encoding="utf-8") as fd:
            for line in fd:
                if match := STATE_LINE.fullmatch(line.strip()):
                    out[match.group(1)] = match.group(3)
        return out

    @staticmethod
    def _mbit(value):
        """Return a FireQOS rate (bytes per second) in Mbit/s, or None when it is not a number."""
        return int(value) * 8 // 1000000 if str(value).isdigit() else None

    def qosStats(self):  # pylint: disable=too-many-locals
        """Return tc counters of every FireQOS class, labelled with its FireQOS interface and class name, and the host QoS URI for hq classes."""
        uris = {}
        for intf, classes in self.hostQoS.items():
            for device in {cls.get("device", intf) for cls in classes}:
                for qosType in ("input", "output"):
                    uris[f"{device}-{qosType}"] = {f"hq{idx}": cls["uri"] for idx, cls in enumerate(self._deviceClasses(device))}
        out = []
        for fname in sorted(glob.glob(os.path.join(FIREQOS_STATE, "*.conf"))):
            state = self._fireqosState(fname)
            dev, name = state.get("interface_realdev", ""), state.get("interface_name", "")
            if not DEVICE.fullmatch(dev) or not DEVICE.fullmatch(name):
                continue
            limits = {}
            for key, val in state.items():
                if key.startswith("class_") and key.endswith("_classid") and CLASSID.fullmatch(val):
                    limits[val] = (state.get(f"{key[:-8]}_rate"), state.get(f"{key[:-8]}_ceil"))
            tcout, _err = externalCommand(f"tc -j -s class show dev {dev}")
            stats = {str(item.get("handle")): item["stats"] for item in json.loads(tcout or "[]") if isinstance(item, dict) and isinstance(item.get("stats"), dict)}
            for entry in state.get("interface_classes", "").split():
                cname, _, classid = entry.partition("|")
                if classid not in stats:
                    continue
                rate, ceil = (state.get("interface_rate"), state.get("interface_ceil")) if cname == "TOTAL" else limits.get(classid, (None, None))
                item = {"interface": name, "device": dev, "direction": state.get("interface_inout"), "name": cname, "classid": classid}
                item.update({"uri": uris.get(name, {}).get(cname), "commit_mbit": self._mbit(rate), "max_mbit": self._mbit(ceil)})
                item.update({key: int(stats[classid].get(key, 0)) for key in STAT_KEYS})
                out.append(item)
        return out

    def reportQoSStats(self):
        """Upload the FireQOS class counters of this host to the Frontend; a failure is logged and never stops the Ruler."""
        try:
            classes = self.qosStats()
        except (OSError, ValueError, TypeError) as ex:
            self.logger.warning(f"Failed to read FireQOS class counters: {ex}")
            return
        data = {"time": getUTCnow(), "classes": classes}
        self.requestHandler.makeHttpCall("PUT", f"/api/{self.sitename}/frontend/qosstats/{quote(self.hostname, safe='')}", data=data, retries=1, raiseEx=False, useragent="Ruler")

    def _installQos(self, newFile):
        """Install newFile and restart FireQOS; when FireQOS fails, restore the previous file, restart it and re-raise."""
        backup = f"{FIREQOS_CONF}.previous"
        shutil.copyfile(FIREQOS_CONF, backup)
        shutil.move(newFile, FIREQOS_CONF)
        try:
            self.restartQos()
        except FailedInterfaceCommand:
            self.logger.error("FireQOS failed to start with the new rules. Restoring the previous rules.")
            shutil.move(backup, FIREQOS_CONF)
            self.restartQos()
            raise

    def getAllQOSed(self):
        """Read all configs and prepare qos doc."""
        self.logger.info("Getting All QoS rules.")
        self.getParams()
        fName = ""
        with tempfile.NamedTemporaryFile(delete=False, mode="w+") as tmpFile:
            fName = tmpFile.name
            self.addVlanQoS(tmpFile)
            self.addHostQoS()
            self.addRSTQoS(tmpFile)
            self.addHostQoSBlocks(tmpFile)
        return fName

    def startqos(self):
        """Main Start."""
        newFile = self.getAllQOSed()
        try:
            if not filecmp.cmp(newFile, FIREQOS_CONF):
                self.logger.info("QoS rules are not equal. putting new config file")
                self._installQos(newFile)
            elif os.path.getsize(newFile) and not self.fireqosActive():
                self.logger.info("QoS rules are equal, but FireQOS has no rules applied. Restarting fireqos")
                os.unlink(newFile)
                self.restartQos()
            else:
                self.logger.info("QoS rules are equal. NTD")
                os.unlink(newFile)
        except FailedInterfaceCommand:
            self.publishHostQoS(False)
            raise
        self.publishHostQoS(True)
