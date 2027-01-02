#!/usr/bin/env python3
# pylint: disable=line-too-long
"""Everything goes here when they do not fit anywhere else.

Copyright 2017 California Institute of Technology
   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at
       http://www.apache.org/licenses/LICENSE-2.0
   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2016 California Institute of Technology
Date                    : 2018/11/26
"""

import json

from SiteFE.SlackReporter.slackreporter import notifyStateChange
from SiteRMLibs.DefaultParams import DELTA_COMMIT_TIMEOUT, DELTA_REMOVE_TIMEOUT
from SiteRMLibs.MainUtilities import getLoggingObject, getUTCnow


class StateMachine:
    """State machine for Frontend and policy service."""

    def __init__(self, config):
        self.config = config
        self.logger = getLoggingObject(config=self.config, service="PolicyService")
        self.limit = 100

    def stateChangerDelta(self, dbObj, newState, **kwargs):
        """Delta State change."""
        tNow = getUTCnow()
        self.logger.info("Changing delta %s to %s", kwargs["uid"], newState)
        dbObj.update("deltas", [{"uid": kwargs["uid"], "state": newState, "updatedate": tNow}])
        dbObj.insert(
            "states",
            [{"deltaid": kwargs["uid"], "state": newState, "insertdate": tNow}],
        )
        notifyStateChange(dbObj, newState, kwargs, self.logger)

    @staticmethod
    def modelstatechanger(dbObj, newState, errmsg=None, **kwargs):
        """Model State change; errmsg (if given) is stored as JSON in the delta error column."""
        tNow = getUTCnow()
        dbOut = {"uid": kwargs["uid"], "modadd": newState, "updatedate": tNow}
        if errmsg:
            dbOut["error"] = json.dumps(errmsg, default=str)
        dbObj.update("deltas", [dbOut])

    def modelstatecancel(self, dbObj, **kwargs):
        """Cancel Model addition."""
        modadd = kwargs.get("modadd")
        if modadd in ["idle"]:
            self.modelstatechanger(dbObj, "removed", **kwargs)
        elif modadd in ["add", "added"]:
            self.modelstatechanger(dbObj, "remove", **kwargs)

    def _newdelta(self, dbObj, delta, state):
        """Add new delta to db."""
        dbOut = {
            "uid": delta["ID"],
            "insertdate": int(delta["insertdate"]),
            "updatedate": int(delta["updatedate"]),
            "state": str(state),
            "deltat": str(delta["Type"]),
            "content": json.dumps(delta["content"]),
            "modelid": str(delta["modelId"]),
            "modadd": str(delta.get("modadd", "idle")),
            "error": json.dumps(delta["Error"], default=str) if delta.get("Error") else "",
        }
        dbObj.insert("deltas", [dbOut])
        dbOut["state"] = delta["State"]
        self.stateChangerDelta(dbObj, delta["State"], **dbOut)

    def accepting(self, dbObj, delta):
        """Marks delta as accepted."""
        self._newdelta(dbObj, delta, "accepted")

    def accepted(self, dbObj):
        """Marks delta as accepted."""
        # Get all deltas in accepted state and check timeout
        for dbentry in dbObj.get(
            "deltas",
            search=[
                ["state", "accepted"],
                ["insertdate", "<", getUTCnow() - DELTA_COMMIT_TIMEOUT],
            ],
            limit=50,
        ):
            self.logger.info("Delta %s is in accepted state for more than %s seconds. Changing to remove state.", dbentry["uid"], DELTA_COMMIT_TIMEOUT)
            self.stateChangerDelta(dbObj, "remove", **dbentry)

    def commit(self, dbObj, delta):
        """Marks delta as committing."""
        self.stateChangerDelta(dbObj, "committing", **delta)

    def committing(self, dbObj):
        """Committing state Check."""
        # it should change state only if there are no activating deltas right now
        # Otherwise print message that I have to wait
        activating_deltas = dbObj.get("deltas", search=[["state", "activating"]])

        for delta in activating_deltas:
            if delta["updatedate"] < int(getUTCnow() - 180):
                return f"Not able to accept new deltas. Delta {delta['uid']} is still in state activating after 3 minutes."

        if activating_deltas:
            self.logger.info("There are deltas still in activating state.")
            return None

        for delta in dbObj.get("deltas", search=[["state", "committing"]]):
            self.stateChangerDelta(dbObj, "committed", **delta)
            self.modelstatechanger(dbObj, "add", **delta)
        return None

    def committed(self, dbObj):
        """Committed state Check."""
        for delta in dbObj.get("deltas", search=[["state", "committed"]]):
            self.stateChangerDelta(dbObj, "activating", **delta)

    def activating(self, dbObj):
        """Check on all deltas in state activating."""
        for delta in dbObj.get("deltas", search=[["state", "activating"]]):
            modadd = delta.get("modadd")
            if modadd in ["added", "removed"]:
                self.stateChangerDelta(dbObj, "activated", **delta)
            if modadd == "failed":
                self.stateChangerDelta(dbObj, "failed", **delta)

    def activated(self, dbObj):
        """Check on all activated state deltas."""
        for delta in dbObj.get("deltas", search=[["state", "activated"]]):
            if delta.get("modadd") == "removed":
                self.stateChangerDelta(dbObj, "remove", **delta)

    def remove(self, dbObj):
        """Check on all remove state deltas."""
        # Remove fully from database
        for delta in dbObj.get(
            "deltas",
            search=[
                ["state", "remove"],
                ["updatedate", "<", int(getUTCnow() - DELTA_REMOVE_TIMEOUT)],
            ],
        ):
            self.modelstatecancel(dbObj, **delta)
            self.stateChangerDelta(dbObj, "removed", **delta)

    @staticmethod
    def removed(dbObj):
        """Check on all remove state deltas."""
        # Remove fully from database
        for delta in dbObj.get("deltas", search=[["state", "removed"]]):
            print(f"Remove {delta['id']} delta")
            dbObj.delete("deltas", [["id", delta["id"]]])

    def failed(self, dbObj, delta):
        """Marks delta as failed. This is only during submission"""
        self._newdelta(dbObj, delta, "failed")
