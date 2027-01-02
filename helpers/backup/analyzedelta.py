#!/usr/bin/env python3
"""Print delta information."""

import ast
import pprint
import sys
import tempfile

from SiteFE.PolicyService import policyService as polS
from SiteFE.PolicyService.stateMachine import StateMachine
from SiteRMLibs.GitConfig import getGitConfig
from SiteRMLibs.MainUtilities import (
    decodebase64,
    evaldict,
    getAllHosts,
    getDBConn,
    getStreamLogger,
    getVal,
)

CONFIG = getGitConfig()
LOGGER = getStreamLogger()
STATEMACHINE = StateMachine(LOGGER)


def getdeltaAll(sitename, deltaUID):  # pylint: disable=too-many-locals
    """Get Delta Info"""
    dbI = getDBConn("analyzedelta")
    dbobj = getVal(dbI, sitename=sitename)
    policer = polS.PolicyService(CONFIG, LOGGER)
    for delta in dbobj.get("deltas"):
        if delta["uid"] != deltaUID:
            continue
        delta["addition"] = evaldict(delta["addition"])
        delta["reduction"] = evaldict(delta["reduction"])
        print("=" * 80)
        print("Delta UID  :  ", delta["uid"])
        print("Delta RedID:  ", delta["reductionid"])
        print("Delta State:  ", delta["state"])
        print("Delta ModAdd: ", delta["modadd"])
        print("Delta InsDate:", delta["insertdate"])
        print("Delta Update: ", delta["updatedate"])
        print("Delta Model:  ", delta["modelid"])
        print("Delta connID: ", delta["connectionid"])
        print("Delta Deltatype: ", delta["deltat"])
        print("-" * 20)
        pprint.pprint(delta)
        print("Delta times")
        for deltatimes in dbobj.get("states", search=[["deltaid", delta["uid"]]]):
            print(f"State: {deltatimes['state']} Date: {deltatimes['insertdate']}")
        if delta["deltat"] in ["reduction", "addition"]:
            for hostname in list(delta[delta["deltat"]]["hosts"].keys()):
                print("-" * 20)
                print(f"Host States {hostname}")
                for hoststate in dbobj.get(
                    "hoststates",
                    search=[["deltaid", delta["uid"]], ["hostname", hostname]],
                ):
                    print(f"Host {hostname} State {hoststate['state']}")
                    print(f"Insertdate {hoststate['insertdate']} UpdateDate {hoststate['updatedate']}")
                    print("-" * 20)
                    print("Host State History")
                    for hstatehistory in dbobj.get(
                        "hoststateshistory",
                        search=[["deltaid", delta["uid"]], ["hostname", hostname]],
                    ):
                        print(f"State: {hstatehistory['state']}, Date: {hstatehistory['insertdate']}")
        toDict = ast.literal_eval(str(delta["content"]))
        jOut = getAllHosts(dbI)
        for key in ["reduction", "addition"]:
            print(list(toDict.keys()))
            if toDict.get(key):
                print("Got Content %s for key %s", toDict[key], key)
                with tempfile.NamedTemporaryFile(delete=False, mode="w+") as tmpFile:
                    try:
                        tmpFile.write(toDict[key])
                    except ValueError as ex:
                        print(
                            "Received ValueError. More details %s. Try to write normally with decode",
                            ex,
                        )
                        tmpFile.write(decodebase64(toDict["content"][key]))
                print(f"For {key} this is delta location {tmpFile.name}")
            # parseDeltaRequest is no longer in PolicyService; this expert helper needs porting to deltaToModel.
            out = policer.parseDeltaRequest(tmpFile.name, jOut)  # pylint: disable=no-member
            if not out:
                out = policer.parseDeltaRequest(tmpFile.name, jOut, sitename)  # pylint: disable=no-member
                print(out)


if __name__ == "__main__":
    getdeltaAll(sys.argv[1], sys.argv[2])
