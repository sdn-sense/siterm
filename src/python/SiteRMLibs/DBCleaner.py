#!/usr/bin/env python3
"""Database cleaner"""

import os
import traceback
from datetime import timedelta

import pymysql
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.MainUtilities import (
    getDBConn,
    getLoggingObject,
    getSiteNameFromConfig,
    getUTCnow,
    getVal,
)


class DBCleaner:
    """DBCleaner class"""

    def __init__(self, config, sitename):
        self.config = config
        self.sitename = sitename
        self.logger = getLoggingObject(config=self.config, service="DBCleaner")
        self.dbI = getVal(getDBConn("DBWorker", self), sitename=self.sitename)
        self.nextRun = int(getUTCnow() - 1)  # Make sure runs first time

    def refreshthread(self):
        """Call to refresh thread for this specific class and reset parameters"""
        # Just a place holder (no need to change anything for DBCleaner)
        return

    def cleanAuth(self):
        """Clean refresh_tokens"""
        olderthan = timedelta(hours=int(os.environ.get("REFRESH_TOKEN_TTL_HOURS", "12"))).total_seconds()
        timestamp = int(getUTCnow() - olderthan)
        self.logger.info("Cleaning refresh_tokens older than %s", timestamp)
        try:
            self.dbI.delete_comp("refresh_tokens", "expires_at", "<", timestamp)
        except pymysql.OperationalError as ex:
            self.logger.error("Operational error while cleaning refresh_tokens: %s", ex)

    def clean(self, dbtable, olderthan):
        """Clean the database"""
        self.logger.info("Cleaning %s for %s", dbtable, self.sitename)
        time_collumn = self.dbI.get_timestamp_column(dbtable)
        if not time_collumn:
            self.logger.info("No timestamp column found for %s. Skipping.", dbtable)
            return

        deleted = self.dbI.delete_comp(dbtable, time_collumn, "<", int(getUTCnow() - olderthan))

        if deleted:
            self.logger.info("Deleted %s rows from %s", deleted, dbtable)

    def startwork(self):
        """Start the cleaner"""
        if self.nextRun > getUTCnow():
            return
        self.nextRun = int(getUTCnow() + 360)  # Run every 5 minutes
        self.logger.info("Starting cleaner")
        for table in [
            "debugrequests",
            "deltas",
            "deltatimestates",
            "hosts",
            "models",
            "servicestates",
            "states",
            "hoststates",
            "hoststateshistory",
            "switch",
            "snmpmon",
            "serviceaction",
            "bgpforcerescan",
            "activeDeltas",
            "instancestartend",
            "deltasusertracking",
            "deltaidempotency",
            "debugworkers",
            "senseomonitor",
            "slackreports",
        ]:
            self.logger.info("Cleaning %s", table)
            try:
                self.clean(table, 7 * 86400)
            except Exception as e:  # noqa: BLE001
                self.logger.error("Error cleaning %s: %s", table, e)
                self.logger.error("Full traceback: %s", traceback.format_exc())
        self.cleanAuth()
        self.logger.info("Cleaner finished")


if __name__ == "__main__":
    logObj = getLoggingObject(logType="StreamLogger", service="DBCleaner")
    gconfig = getGitConfig()
    siteName = getSiteNameFromConfig(gconfig)
    dbworker = DBCleaner(gconfig, siteName)
    dbworker.startwork()
