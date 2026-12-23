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

import json
import os
import re
import tempfile

from SiteRMLibs.CustomExceptions import (
    ConfigException,
    FailedGetDataFromFE,
    FailedInterfaceCommand,
    OverSubscribeException,
)
from SiteRMLibs.ipaddr import getInterfaceSpeed
from SiteRMLibs.MainUtilities import execute as executeCmd
from SiteRMLibs.MainUtilities import externalCommand, getUTCnow
from SiteRMLibs.QoSValidator import validateQoSConfig

COMPONENT = "QOS"
FIREQOS_CONF = "/etc/firehol/fireqos.conf"
ADMIN_BEGIN = "# SiteRM admin QoS begin, version {version}\n"
ADMIN_END = "# SiteRM admin QoS end\n"
MAX_ERROR = 4000
# Maps qos.shaping config value to the FireQOS interface direction keyword.
SHAPING_DIRECTIONS = {"bidirectional": "bidirectional", "ingress": "input", "egress": "output"}


class AdminQoSError(Exception):
    """Admin QoS policy could not be applied. final: FireQOS refused it, do not retry the same version."""

    def __init__(self, message, final=False):
        super().__init__(message)
        self.final = final


class QOS:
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
        # Admin QoS (qos.admin_control): last applied state, its FireQOS section and committed mbit per device
        self.adminState = {}
        self.adminSection = ""
        self.adminCommitted = {}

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
            # Take out reserved and what the admin QoS policy committed from intf_max
            self.params[interface]["intf_max"] -= self.params[interface]["intf_reserve"]
            self.params[interface]["intf_max"] -= self.adminCommitted.get(interface, 0)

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

    def prepareQoSFileL3(self, tmpFD, allQoS):
        """Add L3 QoS TC Rules"""
        added = {}
        direction = self._shapingDirection()
        for qosType, mtype in {"input": "src", "output": "dst"}.items():
            if direction not in (qosType, "bidirectional"):
                continue
            for intf, items in allQoS.items():
                for item in items["items"]:
                    if intf not in added or added[intf][qosType] == 0:
                        added.setdefault(intf, {"input": 0, "output": 0})
                        tmpFD.write("\n# SENSE L3 Routing Private NS Request\n")
                        tmpFD.write(f"interface46 {intf} {intf}-{qosType} {qosType} rate {items['total']}mbit {self.qosparams}\n")
                    tmpFD.write(f"  # priority{added[intf][qosType]} belongs to {item['uri']} service\n")
                    totalRate = self._overcommitCheck(items["master_intf"], item["reqRate"], items["total"])
                    tmpFD.write(f"  class priority{added[intf][qosType]} commit {item['reqRate']}mbit max {totalRate}mbit\n")
                    added[intf][qosType] += 1
                    for key, match in {
                        "dst_ipv4": "match",
                        "dst_ipv6": "match6",
                    }.items():
                        for ipval in item["bwDict"].get(key, []):
                            self.addMatchEntry(tmpFD, match, mtype, ipval)
                tmpFD.write("  # Default - all remaining traffic gets mapped to default class\n")
                tmpFD.write(f"  class default commit {items['reserved']}mbit max {items['total']}mbit\n")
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

    def getAllQOSed(self):
        """Read all configs and prepare qos doc."""
        self.logger.info("Getting All QoS rules.")
        self.getParams()
        fName = ""
        try:
            with tempfile.NamedTemporaryFile(delete=False, mode="w+") as tmpFile:
                fName = tmpFile.name
                self.addVlanQoS(tmpFile)
                self.addRSTQoS(tmpFile)
        except Exception:
            if fName:
                os.unlink(fName)
            raise
        return fName

    @staticmethod
    def _readText(path):
        """Return file content, None if it does not exist."""
        try:
            with open(path, "r", encoding="utf-8") as fd:
                return fd.read()
        except FileNotFoundError:
            return None

    @staticmethod
    def _writeAtomic(path, content):
        """Write to a temp file in the same directory and replace, so readers never see a half written file."""
        fd, tmpName = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(content)
            os.chmod(tmpName, 0o644)
            os.replace(tmpName, path)
        except BaseException:
            if os.path.exists(tmpName):
                os.unlink(tmpName)
            raise

    def _senseQoSOn(self):
        """SENSE QoS rules are applied on this host (not norules, not noqos)"""
        return not self.config.getboolean("agent", "norules") and not self.config.getboolean("agent", "noqos")

    def _compose(self, sense):
        """Admin section first, then the SENSE sections"""
        return f"{self.adminSection}\n{sense}" if self.adminSection and sense else self.adminSection + sense

    def _adminLoad(self):
        """Load the last applied admin QoS state. Missing or broken files mean nothing is applied."""
        self.adminState = {"version": 0, "enabled": False, "committed": {}, "failed": []}
        self.adminSection, self.adminCommitted = "", {}
        raw = self._readText(f"{self.workDir}/adminqos.json")
        if raw is None:
            return
        try:
            data = json.loads(raw)
            committed = {dev: int(val) for dev, val in data["committed"].items()}
            self.adminState = {"version": int(data["version"]), "enabled": bool(data["enabled"]), "committed": committed, "failed": list(data.get("failed") or [])}
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as ex:
            self.logger.warning(f"No usable adminqos.json, treating admin QoS as not applied: {ex}")
            return
        if self.adminState["enabled"]:
            self.adminSection = self._readText(f"{self.workDir}/adminqos.conf") or ""
            self.adminCommitted = committed

    def _adminSave(self, state):
        """Persist admin state. adminqos.json goes last, it is what says the rest is applied."""
        confFile = f"{self.workDir}/adminqos.conf"
        if self.adminSection:
            self._writeAtomic(confFile, self.adminSection)
        elif os.path.exists(confFile):
            os.unlink(confFile)
        self._writeAtomic(f"{self.workDir}/adminqos.json", json.dumps(state))

    def _reportAdminQoS(self, version, state, error=None, applied=None):
        """Report admin QoS state for a version to the Frontend. True if the Frontend took it."""
        out = self.requestHandler.makeHttpCall(
            "PUT",
            f"/api/{self.sitename}/qos/{self.hostname}/status",
            data={"version": version, "state": state, "error": error, "applied": applied},
            retries=1,
            raiseEx=False,
            useragent="Ruler",
        )
        return out[1] == 200

    def _senseSections(self):
        """FireQOS text of the SENSE deltas (empty if SENSE QoS is off) and the mbit left per device after SENSE VLANs"""
        text = ""
        if self._senseQoSOn():
            # Called before the layer 2/3 actions of this run, which still need activeNow as the previous state
            saved, self.activeNow = self.activeNow, self.activeNew  # pylint: disable=attribute-defined-outside-init
            try:
                fName = self.getAllQOSed()
            finally:
                self.activeNow = saved  # pylint: disable=attribute-defined-outside-init
            text = self._readText(fName)
            os.unlink(fName)
        else:
            self.getParams()
        return text, {intf: max(self.params[intf]["intf_max"], 0) for intf in self.config.get("agent", "interfaces")}

    @staticmethod
    def _dropConflicts(committed, sense):
        """FireQOS allows one interface block per device: SENSE L3 blocks (hostlevel, or privatens on the master NIC)
        must not share a device with the admin policy. Returns (SENSE text without those blocks, [(device, uri)])."""
        blocks = []  # [device, lines]
        for line in sense.splitlines(keepends=True):
            match = re.match(r"\s*interface(?:46)?\s+(\S+)", line)
            if match or not blocks:
                blocks.append([match.group(1) if match else None, []])
            blocks[-1][1].append(line)
        kept, conflicts = [], []
        for dev, lines in blocks:
            uris = [found.group(1) for found in (re.search(r"belongs to (\S+) service", line) for line in lines) if found]
            if dev in committed and uris:
                conflicts.append((dev, uris[0]))
            else:
                kept.extend(lines)
        return "".join(kept), conflicts

    def _checkConflicts(self, committed, sense):
        """Raise if a SENSE L3 delta uses a device of the admin policy"""
        _, conflicts = self._dropConflicts(committed, sense)
        if conflicts:
            raise AdminQoSError(f"device {conflicts[0][0]} used by admin QoS and SENSE L3 delta {conflicts[0][1]}")

    def _restoreFireqos(self, old):
        """Put the previous fireqos.conf back and start it again"""
        if old is None:
            os.unlink(FIREQOS_CONF)
        else:
            self._writeAtomic(FIREQOS_CONF, old)
        try:
            self.restartQos()
        except (FailedInterfaceCommand, OSError) as ex:
            self.logger.error(f"Failed to start FireQOS with the previous rules: {ex}")

    def _installFireqos(self, content):
        """Replace fireqos.conf with content and restart FireQOS. On failure restore the old file."""
        old = self._readText(FIREQOS_CONF)
        if content == old:
            if content and not self.fireqosActive():
                self.restartQos()
            return
        if old is not None:
            self._writeAtomic(f"{self.workDir}/fireqos.conf.bak", old)
        self._writeAtomic(FIREQOS_CONF, content)
        try:
            self.restartQos()
        except (FailedInterfaceCommand, OSError) as ex:
            self._restoreFireqos(old)
            raise AdminQoSError(str(ex)[:MAX_ERROR], final=True) from ex

    def _tcClasses(self, devices, config=""):
        """tc class statistics per device, plus the <dev[:11]>-ifb device FireQOS shapes input on"""
        out = {}
        ifbs = [f"{dev[:11]}-ifb" for dev in re.findall(r"^\s*interface(?:46)?\s+(\S+)\s+\S+\s+(?:input|bidirectional)\b", config, re.M) if dev in devices]
        for dev in [*devices, *dict.fromkeys(ifbs)]:
            try:
                out[dev] = json.loads(externalCommand(f"tc -j -s class show dev {dev}")[0])
            except (OSError, ValueError) as ex:
                self.logger.warning(f"Could not read tc classes of {dev}: {ex}")
        return out

    def _applyAdminQoS(self, version, enabled, config):
        """Validate and install admin section plus SENSE sections. Returns what to report as applied."""
        saved = (self.adminSection, self.adminCommitted)
        self.adminSection, self.adminCommitted = "", {}
        try:
            sense, available = self._senseSections()
            committed = {}
            if enabled:
                config = config.replace("\r\n", "\n")
                committed = validateQoSConfig(config, available)
                self._checkConflicts(committed, sense)
                self.adminSection = ADMIN_BEGIN.format(version=version) + config.strip("\n") + "\n" + ADMIN_END
                # All admin devices are kept, also with 0 committed: they are what the conflict check needs
                self.adminCommitted = committed
                if any(committed.values()):
                    # SENSE classes are sized against what the admin commits leave
                    sense, _ = self._senseSections()
            self._installFireqos(self._compose(sense))
        except BaseException:
            self.adminSection, self.adminCommitted = saved
            raise
        return {"admin": self.adminSection, "tc": self._tcClasses(committed, config if enabled else ""), "committed": committed}

    def adminQoS(self):
        """Apply the admin QoS policy of this host from the Frontend (qos.admin_control).
        Runs before and independent of agent.norules and agent.noqos."""
        self._adminLoad()
        if self.qosStopped():
            self.logger.info("QoS is stopped site wide. Admin QoS is not applied.")
            return
        try:
            desired = self.getData(f"/api/{self.sitename}/qos/{self.hostname}/desired")
        except FailedGetDataFromFE as ex:
            self.logger.warning(f"Failed to get admin QoS from FE. Keep previous state. Error: {ex}")
            return
        version, enabled = int(desired.get("version", 0)), bool(desired.get("enabled", False))
        state = self.adminState
        if (version, enabled) == (state["version"], state["enabled"]):
            if enabled and not self._senseQoSOn() and self.adminSection and not self.fireqosActive():
                self.restartQos()
            return
        failed = state["failed"]
        if failed[:2] == [version, enabled] and len(failed) == 3:
            # FireQOS refused this one and we rolled back. Report again, but do not flap the rules every run.
            # If the rollback restart failed too, nothing is running: bring the previous rules back (startqos does it when SENSE QoS is on).
            if not self._senseQoSOn() and self._readText(FIREQOS_CONF) and not self.fireqosActive():
                self.restartQos()
            self._reportAdminQoS(version, "failed", failed[2])
            return
        try:
            applied = self._applyAdminQoS(version, enabled, str(desired.get("config", "")))
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # Anything that stops the apply is reported, the rules in place stay.
            self.logger.error(f"Admin QoS version {version} failed: {ex}")
            error = str(ex)[:MAX_ERROR]
            if isinstance(ex, AdminQoSError) and ex.final:
                self._adminSave({**{k: state[k] for k in ("version", "enabled", "committed")}, "failed": [version, enabled, error]})
            self._reportAdminQoS(version, "failed", error)
            return
        # State is saved only once the Frontend has the report, otherwise the next run reports again.
        if self._reportAdminQoS(version, "applied" if enabled else "disabled", None, applied):
            self._adminSave({"version": version, "enabled": enabled, "committed": self.adminCommitted})

    def startqos(self):
        """Main Start."""
        newFile = self.getAllQOSed()
        sense = self._readText(newFile)
        os.unlink(newFile)
        # A SENSE delta may arrive after the admin policy was applied. FireQOS would refuse two blocks for one device,
        # so only the conflicting SENSE blocks are left out.
        sense, conflicts = self._dropConflicts(self.adminCommitted, sense)
        for dev, uri in conflicts:
            self.logger.error(f"device {dev} used by admin QoS and SENSE L3 delta {uri}. SENSE QoS for it is not applied.")
        content = self._compose(sense)
        if content != self._readText(FIREQOS_CONF):
            self.logger.info("QoS rules are not equal. putting new config file")
            self._writeAtomic(FIREQOS_CONF, content)
            self.restartQos()
        elif content and not self.fireqosActive():
            self.logger.info("QoS rules are equal, but FireQOS has no rules applied. Restarting fireqos")
            self.restartQos()
        else:
            self.logger.info("QoS rules are equal. NTD")
