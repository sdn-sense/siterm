#!/usr/bin/env python3
"""
Switch Worker for SiteRM for each individual switch.

Authors:
  Justas Balcas jbalcas (at) es.net

Date: 2022/05/19
"""

import os

from SiteRMLibs.Backends.main import Switch
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.MainUtilities import getLoggingObject, getSiteNameFromConfig, getUTCnow


class SwitchWorker:
    """Config Fetcher from Github."""

    def __init__(self, config, sitename, device):
        self.config = config
        self.sitename = sitename
        self.device = device
        self.logger = getLoggingObject(config=self.config, service="SwitchWorker")
        self.switch = Switch(config, sitename)
        self.config = None
        self.renewsNeeded = 1
        self.lastRenew = 0

    def refreshthread(self):
        """Call to refresh thread for this specific class and reset parameters"""
        self.config = getGitConfig()
        self.switch = Switch(self.config, self.sitename)

    def _clearFirstRunMarker(self):
        """Remove the first-run marker (if any) once data has been pulled from
        the device, so the LookUpService MultiWorker knows it can proceed
        instead of waiting on a blind sleep.
        """
        fname = f"{self.config.get(self.sitename, 'privatedir')}/SwitchWorker/{self.device}.firstrun"
        if os.path.isfile(fname):
            try:
                os.unlink(fname)
                self.logger.info("Cleared first-run marker %s", fname)
            except OSError as ex:
                self.logger.error("Got OS Error removing %s. %s", fname, ex)

    def startwork(self):
        """Start Switch Worker Service."""
        self.logger.info("Starting Switch Worker for %s", self.device)
        fname = f"{self.config.get(self.sitename, 'privatedir')}/SwitchWorker/{self.device}.update"
        if os.path.isfile(fname):
            self.logger.info("Renew is needed for %s", self.device)
            self.renewsNeeded = 1
            try:
                os.unlink(fname)
            except OSError as ex:
                self.logger.error("Got OS Error removing %s. %s", fname, ex)
        # Nothing else re-polls an idle device, so an unreachable one would otherwise go unnoticed.
        renewInterval = self.config.get("daemoncontrols", "SwitchWorker", {}).get("renewinterval", 600)
        if not self.renewsNeeded and getUTCnow() - self.lastRenew >= renewInterval:
            self.logger.info("Last successful renew for %s is older than %ss. Forcing renew.", self.device, renewInterval)
            self.renewsNeeded = 1
        if self.renewsNeeded:
            self.logger.info("Renew needed for %s. Renewing %s times.", self.device, self.renewsNeeded)
            self.switch.getinfoNew(self.device)
            self.renewsNeeded -= 1
            self.lastRenew = getUTCnow()
            self._clearFirstRunMarker()
        else:
            self.logger.info("No renew needed for %s", self.device)
            self._clearFirstRunMarker()


if __name__ == "__main__":
    logObj = getLoggingObject(logType="StreamLogger", service="SwitchWorker")
    gconfig = getGitConfig()
    siteName = getSiteNameFromConfig(gconfig)
    logObj.info("Starting Switch Worker for %s", siteName)
    for dev in gconfig.get(siteName, "switch"):
        swWorker = SwitchWorker(gconfig, siteName, dev)
        swWorker.startwork()
        logObj.info("Finished Switch Worker for %s", dev)
    logObj.info("Switch Worker finished all devices.")
