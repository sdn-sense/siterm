#!/usr/bin/env python3
# pylint: disable=R0902, R0912, line-too-long
"""Ruler component pulls all actions from Site-FE and applies these rules on
DTN.

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2022/01/20
"""

import os

from SiteRMAgent.Ruler.Components.DSCP import DSCP
from SiteRMAgent.Ruler.Components.QOS import QOS
from SiteRMAgent.Ruler.Components.Routing import Routing
from SiteRMAgent.Ruler.Components.VInterfaces import VInterfaces
from SiteRMAgent.Ruler.OverlapLib import OverlapLib
from SiteRMLibs.BWService import BWService
from SiteRMLibs.CustomExceptions import CONFIG_MISMATCH, FailedGetDataFromFE, ServiceWarning
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.HTTPLibrary import Requests
from SiteRMLibs.MainUtilities import (
    contentDB,
    createDirs,
    evaldict,
    getFileContentAsJson,
    getFullUrl,
    getLoggingObject,
    getSiteNameFromConfig,
)
from SiteRMLibs.timing import Timing

COMPONENT = "Ruler"


class Ruler(DSCP, QOS, OverlapLib, BWService, Timing):
    """Ruler class to create interfaces on the system."""

    def __init__(self, config, sitename):
        self.config = config if config else getGitConfig()
        self.logger = getLoggingObject(config=self.config, service="Ruler")
        self.workDir = self.config.get("general", "privatedir") + "/SiteRM/RulerAgent/"
        createDirs(self.workDir)
        self.sitename = sitename
        self.siteDB = contentDB()
        fullUrl = getFullUrl(self.config)
        self.requestHandler = Requests(fullUrl, logger=self.logger)
        self.hostname = self.config.get("agent", "hostname")
        self.logger.info("====== Ruler Start Work. Hostname: %s", self.hostname)
        self.activeDeltas = {}
        self.activeFromFE = {}
        self.activeNew = {}
        self.activeNow = {}
        DSCP.__init__(self)
        QOS.__init__(self)
        OverlapLib.__init__(self)
        # L2,L3 move it to Class Imports at top.
        self.layer2 = VInterfaces(self.config, self.sitename, self.logger, self)
        self.layer3 = Routing(self.config, self.sitename, self.logger, self)

    def refreshthread(self):
        """Call to refresh thread for this specific class and reset parameters"""
        self.config = getGitConfig()
        fullUrl = getFullUrl(self.config)
        self.hostname = self.config.get("agent", "hostname")
        self.layer2 = VInterfaces(self.config, self.sitename, self.logger, self)
        self.layer3 = Routing(self.config, self.sitename, self.logger, self)
        self.requestHandler.close()
        self.requestHandler = Requests(fullUrl, logger=self.logger)

    def getData(self, url):
        """Get data from FE."""
        out = self.requestHandler.makeHttpCall("GET", url, useragent="Ruler")
        if out[1] != 200:
            msg = f"Received a failure getting information from Site Frontend {str(out)}"
            self.logger.critical(msg)
            raise FailedGetDataFromFE(msg)
        return evaldict(out[0])

    def getActiveDeltas(self):
        """Get Delta information."""
        failurefile = f"{self.workDir}/fefailure.json"
        data = {}
        try:
            data = self.getData(f"/api/{self.sitename}/frontend/activedeltas")
        except FailedGetDataFromFE as ex:
            self.siteDB.dumpFileContentAsJson(failurefile, {"exc": str(ex)})
            self.logger.critical("Failed to get data from FE: %s", str(ex))
            raise FailedGetDataFromFE from ex
        if os.path.isfile(failurefile):
            os.remove(failurefile)
        return data

    def activeComparison(self, actKey, actCall):
        """Compare active vs file on node config"""
        self.logger.info(f"Active Comparison for {actKey}")
        if actKey in ["vsw", "kube"]:
            for key, vals in self.activeDeltas.get("output", {}).get(actKey, {}).items():
                if not isinstance(vals, dict):
                    continue
                if self.hostname in vals:
                    if not self._started(vals):
                        # This resource has not started yet. Continue.
                        continue
                    if key in self.activeFromFE.get("output", {}).get(actKey, {}).keys() and self.hostname in self.activeFromFE["output"][actKey][key].keys():
                        if vals[self.hostname] == self.activeFromFE["output"][actKey][key][self.hostname]:
                            continue
                        actCall.modify(
                            vals[self.hostname],
                            self.activeFromFE["output"][actKey][key][self.hostname],
                            key,
                        )
                    else:
                        actCall.terminate(vals[self.hostname], key)
        if actKey == "rst":
            for key, val in self.activeNow.items():
                for uuid, rvals in val.items():
                    if not self.activeNew.get(key, {}).get(uuid, {}):
                        actCall.terminate(rvals, uuid)
                        continue
                    if rvals != self.activeNew.get(key, {}).get(uuid, {}):
                        actCall.terminate(rvals, uuid)

    def activeEnsure(self, actKey, actCall):
        """Ensure all active resources are enabled, configured"""
        self.logger.info(f"Active Ensure for {actKey}")
        if actKey in ["vsw", "kube"]:
            for key, vals in self.activeFromFE.get("output", {}).get(actKey, {}).items():
                if not isinstance(vals, dict):
                    continue
                if self.hostname in vals:
                    if self.checkIfStarted(vals):
                        # Means resource is active at given time.
                        actCall.activate(vals[self.hostname], key)
                    else:
                        # Termination. Here is a bit of an issue
                        # if FE is down or broken - and we have multiple deltas
                        # for same vlan, but different times.
                        # So we are not doing anything to terminate it and termination
                        # will happen at activeComparison - once delta is removed in FE.
                        continue
        if actKey == "rst":
            for key, val in self.activeNew.items():
                for uuid, rvals in val.items():
                    actCall.activate(rvals, uuid)

    def startwork(self):
        """Start execution and get new requests from FE."""
        # if activeDeltas did not change - do not do any comparison
        # Comparison is needed to identify if any param has changed.
        # Otherwise - do precheck if all resources are active
        # And start QOS Ruler if it is configured so.
        activeDeltasFile = f"{self.workDir}/activedeltas.json"
        if os.path.isfile(activeDeltasFile):
            self.activeDeltas = getFileContentAsJson(activeDeltasFile)
        self.activeNow = self.getAllOverlaps(self.activeDeltas)

        self.activeFromFE = self.getActiveDeltas()
        self.activeNew = self.getAllOverlaps(self.activeFromFE)
        if self.activeDeltas != self.activeFromFE:
            self.siteDB.dumpFileContentAsJson(activeDeltasFile, self.activeFromFE)

        if self.config.getboolean("qos", "admin_control"):
            try:
                self.adminQoS()
            except Exception as ex:  # pylint: disable=broad-exception-caught
                # The optional admin feature must never block SENSE layer 2/3 provisioning
                self.logger.error(f"Admin QoS failed unexpectedly, continuing with SENSE rules: {ex}")

        if not self.config.getboolean("agent", "norules"):
            self.logger.info("Agent is configured to apply rules")
            for actKey, actCall in {
                "vsw": self.layer2,
                "rst": self.layer3,
                "kube": self.layer2,
            }.items():
                if self.activeDeltas != self.activeFromFE:
                    self.activeComparison(actKey, actCall)
                self.activeEnsure(actKey, actCall)
            # QoS Can be modified and depends only on Active
            self.activeNow = self.activeNew
            qosStop = {}
            if not self.config.getboolean("agent", "noqos"):
                qosStop = self.qosStopped()
                if not qosStop:
                    self.startqos()
            else:
                self.logger.info("QoS is not configured to be applied")
            if not self.config.getboolean("agent", "nodscp"):
                self.startdscp()
            else:
                self.logger.info("DSCP is not configured to be applied")
            if qosStop:
                ex = ServiceWarning(
                    f"QoS is stopped site wide until {qosStop.get('endtime')} (UTC epoch) "
                    f"by {qosStop.get('requestedby', 'unknown')}. Reason: {qosStop.get('reason', 'not provided')}"
                )
                ex.codes = [CONFIG_MISMATCH]
                raise ex
        else:
            self.logger.info("Agent is not configured to apply rules")
        self.logger.info("Ended function start")


def execute(config=None):
    """Execute main script for SiteRM Agent output preparation."""
    if not config:
        config = getGitConfig()
    siteName = getSiteNameFromConfig(config)
    ruler = Ruler(config, siteName)
    ruler.startwork()


if __name__ == "__main__":
    getLoggingObject(logType="StreamLogger", service="Ruler")
    execute()
