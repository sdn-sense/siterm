#!/usr/bin/env python3
# pylint: disable=E1101
"""
General functions for Backends

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2021/12/01
"""

import copy

from SiteRMLibs.CustomExceptions import ConfigException


def checkConfig(config, site):
    """Get info from config and ensure all params correct."""
    if not config.has_section(site):
        msg = f"SiteName {site} is not defined"
        raise ConfigException(msg)
    for key in ["plugin", "switch"]:
        if not config.has_option(site, key):
            msg = f"Option {key} is not defined in Site Config. Return"
            raise ConfigException(msg)


def cleanupEmpty(output):
    """Final check remove empty dicts/lists inside output."""
    tmpOut = copy.deepcopy(output)
    for swn, swd in list(output["switches"].items()):
        if not swd:
            del tmpOut["switches"][swn]
            continue
        for swp, swpVal in list(output["switches"][swn].items()):
            if not swpVal and not output.get("ports", {}).get(swn, {}).get(swp, {}).get("isAlias"):
                del tmpOut["switches"][swn][swp]
                continue
    return tmpOut


def operStatusHealthy(portData):
    """Return (healthy, operstatus, lineprotocol) for a switch port."""
    healthyset = ("up", "connected")
    operstatus = str(portData.get("operstatus", "") or "").strip()
    lineprotocol = str(portData.get("lineprotocol", "") or "").strip()
    if not operstatus:
        return True, operstatus, lineprotocol
    healthy = operstatus.lower() in healthyset
    if lineprotocol and lineprotocol.lower() not in healthyset:
        healthy = False
    return healthy, operstatus, lineprotocol


def getValFromConfig(config, switch, port, key):
    """Get value from config."""
    tmpVal = config["MAIN"].get(switch, {}).get("ports", {}).get(port, {}).get(key, "")
    try:
        tmpVal = int(tmpVal)
    except (ValueError, TypeError):
        pass
    return tmpVal


def getConfigParams(config, switch, cls=None):
    """
    Get config params from yaml. like what ports allowed to use
    and which to ignore, which vlans for port, or what default vlan range to use

    Note: ansible params (ansparams) are NOT sourced here. They live solely in
    /etc/ansible-conf.yaml and reach SiteRM via the prepared host_vars file
    (see Switch.getAnsibleParams).
    """
    ports = []
    vlanRange = ""
    portsIgnore = []
    if config.has_option(switch, "allports") and config.get(switch, "allports") and switch in cls.switches["output"]:
        ports = cls.plugin.getports(cls.switches["output"][switch])
    if config.has_option(switch, "ports"):
        ports = list(set(list(ports) + list(config.get(switch, "ports").keys())))
    if config.has_option(switch, "vlan_range_list"):
        vlanRange = config.get(switch, "vlan_range_list")
    if config.has_option(switch, "ports_ignore"):
        portsIgnore = config.get(switch, "ports_ignore")
    return ports, vlanRange, portsIgnore
