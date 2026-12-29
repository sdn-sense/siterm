#!/usr/bin/env python3
# pylint: disable=line-too-long
"""
Frontend API Calls
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2025 ESnet
@License                : Apache License, Version 2.0
Date                    : 2025/07/14
"""

import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, ConfigDict, Field
from SiteFE.Intents.hostqos import hostShares
from SiteFE.Intents.network import hostQoSUsed, hostsState
from SiteFE.REST.dependencies import (
    DEFAULT_RESPONSES,
    APIResponse,
    apiPublicDeps,
    apiReadDeps,
    apiWriteDeps,
    checkReadyState,
    checkSite,
    forbidExtraQueryParams,
)
from SiteRMLibs.DefaultParams import (
    LIMIT_DEFAULT,
    LIMIT_MAX,
    LIMIT_MIN,
    SERVICE_DOWN_TIMEOUT,
)
from SiteRMLibs.MainUtilities import (
    dumpFileContentAsJson,
    evaldict,
    getFileContentAsJson,
    getstartupconfig,
    getTempDir,
    getUTCnow,
)

startupConfig = getstartupconfig()

router = APIRouter()


# =========================================================
# /api/alive
# =========================================================
@router.get(
    "/alive",
    summary="Check API Health",
    description=("Checks if the API is alive and responsive. It does not check readiness or liveness."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "API is alive.",
                "content": {"application/json": {"example": {"status": "alive"}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def checkAPIHealth(
    request: Request,
    _deps=Depends(apiPublicDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Check the health of the API.
    """
    return APIResponse.genResponse(request, {"status": "alive"})


# =========================================================
# /api/ready
# =========================================================
@router.get(
    "/ready",
    summary="Check API Readiness",
    description=("Checks if the API is ready to serve requests. It requires to wait for LookupService and ProvisioningService to be ready after first run."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "API is ready.",
                "content": {"application/json": {"example": {"status": "ready"}}},
            },
            503: {
                "description": "API is not ready to serve requests.",
                "content": {"application/json": {"example": {"detail": "API is not ready to serve requests."}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def checkAPIReady(
    request: Request,
    deps=Depends(apiPublicDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Check the readiness of the API.
    """
    if not checkReadyState(deps):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API is not ready to serve requests.",
        )
    return APIResponse.genResponse(request, {"status": "ready"})


# ==========================================================
# /api/authentication-method
# ==========================================================
@router.get(
    "/authentication-method",
    summary="Get Authentication Method",
    description=("Returns the token-issuing authentication methods offered by the frontend (M2M and USERPASS)."),
    tags=["Frontend"],
    responses={
        **{
            200: {"description": "Authentication method successfully returned.", "content": {"application/json": {"example": {"auth_method": "M2M"}}}},
        },
        **DEFAULT_RESPONSES,
    },
)
async def getAuthMethod(request: Request, deps=Depends(apiPublicDeps), _forbid=Depends(forbidExtraQueryParams())):
    """
    Get the authentication methods used by the frontend.
    - Returns the token-issuing methods in use: M2M (X.509 cert-challenge) and USERPASS.
    """
    # Starting from 1.6.XX Release, default is two auth methods
    # M2M and User/PASS - that issues token for further communications.
    openid_config = deps["authHandler"].getOpenIDConfiguration()
    return APIResponse.genResponse(
        request,
        [
            {"auth_method": "M2M", "auth_endpoint": f"{openid_config['issuer']}/m2m/token", "refresh_endpoint": f"{openid_config['issuer']}/m2m/token/refresh"},
            {"auth_method": "USERPASS", "auth_endpoint": f"{openid_config['issuer']}/auth/login"},
        ],
    )


# =========================================================
# /api/liveness
# =========================================================
@router.get(
    "/liveness",
    summary="Check API Liveness Status",
    description=("Checks if the API Liveness is functioning correctly. Possible values: ok, error, disabled, unknown."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "Liveness status",
                "content": {"application/json": {"example": {"status": "ok"}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def checkAPILiveness(
    request: Request,
    _deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Check the health of the API.
    """
    if os.path.exists(f"{getTempDir()}/siterm-liveness-disabled"):
        return APIResponse.genResponse(request, {"status": "disabled"})
    if os.path.exists(f"{getTempDir()}/siterm-liveness"):
        with open(f"{getTempDir()}/siterm-liveness", "r", encoding="utf-8") as fd:
            code = fd.read().strip()
            if code == "0":
                return APIResponse.genResponse(request, {"status": "ok"})
            return APIResponse.genResponse(request, {"status": "error", "code": code})
    return APIResponse.genResponse(request, {"status": "unknown", "code": "liveness file not found"})


# =========================================================
# /api/readiness
# =========================================================
@router.get(
    "/readiness",
    summary="Check API Readiness",
    description=("Checks if the API is ready to serve requests. Possible values: ok, error, disabled, unknown."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "API is ready.",
                "content": {"application/json": {"example": {"status": "ok"}}},
            }
        },
        **DEFAULT_RESPONSES,
    },
)
async def checkAPIReadiness(
    request: Request,
    _deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Check the readiness of the API.
    """
    if os.path.exists(f"{getTempDir()}/siterm-readiness-disabled"):
        return APIResponse.genResponse(request, {"status": "disabled"})
    if os.path.exists(f"{getTempDir()}/siterm-readiness"):
        with open(f"{getTempDir()}/siterm-readiness", "r", encoding="utf-8") as fd:
            code = fd.read().strip()
            if code == "0":
                return APIResponse.genResponse(request, {"status": "ok"})
            return APIResponse.genResponse(request, {"status": "error", "code": code})
    return APIResponse.genResponse(request, {"status": "unknown", "code": "readiness file not found"})


# ==========================================================
# /api/frontend/sites
# ==========================================================
@router.get(
    "/frontend/sitename",
    summary="Get Site Name",
    description=("Returns the sitename configured in the system."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "Site name successfully returned.",
                "content": {"application/json": {"example": ["T1_US_ESnet"]}},
            },
            404: {
                "description": "No site configured in the system.",
                "content": {"application/json": {"example": {"detail": "No site configured in the system."}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getAllSites(
    request: Request,
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Get a site name configured in the system.
    - Returns a site name in a list.
    """
    if not deps["config"]["MAIN"].get("general", {}).get("sitename", []):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No site configured in the system.",
        )
    out = deps["config"]["MAIN"].get("general", {}).get("sitename", [])
    if not out:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No site configured in the system.",
        )
    return APIResponse.genResponse(request, [out])


# =========================================================
# /api/frontend/configuration
# =========================================================
@router.get(
    "/frontend/configuration",
    summary="Get Frontend Configuration",
    description=("Returns the frontend configuration in JSON format. "),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "Frontend configuration successfully returned. This configuration is similar to the one used in github rm-configs repo (with preset-defaults).",
                "content": {
                    "application/json": {
                        "example": {
                            "T9_US_SITENAME": {
                                "domain": "sdn-sense.net",
                                "latitude": 32.882648,
                                "longitude": -117.234579,
                                "plugin": "raw",
                                "privatedir": "/opt/siterm/config/T9_US_SITENAME/",
                                "switch": ["switchname1"],
                                "year": 2025,
                            },
                            "switchname1": {
                                "ports": {
                                    "Pc500": {
                                        "capacity": 800000,
                                        "isAlias": "urn:ogf:network:sense-isAlias-sdn-sense.dev:2025:switchname2:PortChannel500",
                                        "wanlink": True,
                                        "vlan_range": ["3611-3619"],
                                        "vlan_range_list": [
                                            3616,
                                            3617,
                                            3618,
                                            3619,
                                            3611,
                                            3612,
                                            3613,
                                            3614,
                                            3615,
                                        ],
                                    },
                                    "Pc502": {
                                        "capacity": 400000,
                                        "isAlias": "urn:ogf:network:sense-isAlias-sdn-sense.dev:2025:switchname2:Port-Channel502",
                                        "wanlink": True,
                                        "vlan_range": ["3611-3619"],
                                        "vlan_range_list": [
                                            3616,
                                            3617,
                                            3618,
                                            3619,
                                            3611,
                                            3612,
                                            3613,
                                            3614,
                                            3615,
                                        ],
                                    },
                                },
                                "vlan_range": ["3611-3619"],
                                "vsw": "switchname1",
                                "vswmp": "switchname1_mp",
                                "qos_policy": {
                                    "traffic_classes": {
                                        "default": 1,
                                        "bestEffort": 2,
                                        "softCapped": 4,
                                        "guaranteedCapped": 7,
                                    },
                                    "max_policy_rate": "268000",
                                    "burst_size": "256",
                                },
                                "rate_limit": False,
                                "vlan_range_list": [
                                    3616,
                                    3617,
                                    3618,
                                    3619,
                                    3611,
                                    3612,
                                    3613,
                                    3614,
                                    3615,
                                ],
                                "all_vlan_range_list": [
                                    3616,
                                    3617,
                                    3618,
                                    3619,
                                    3611,
                                    3612,
                                    3613,
                                    3614,
                                    3615,
                                ],
                            },
                            "general": {
                                "logLevel": "DEBUG",
                                "privatedir": "/opt/siterm/config/",
                                "probes": ["https_v4_siterm_2xx"],
                                "sitename": "T9_US_SITENAME",
                                "webdomain": "https://web.sdn-sense.net:443",
                                "logDir": "/var/log/siterm-site-fe/",
                            },
                            "ansible": {
                                "private_data_dir": "/opt/siterm/config/ansible/sense/",
                                "inventory": "/opt/siterm/config/ansible/sense/inventory/inventory.yaml",
                                "inventory_host_vars_dir": "/opt/siterm/config/ansible/sense/inventory/host_vars/",
                                "rotate_artifacts": 100,
                                "ignore_logging": False,
                                "verbosity": 0,
                                "debug": False,
                            },
                            "debuggers": {
                                "iperf-server": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "minport": 40000,
                                    "maxports": 2000,
                                    "defaults": {"onetime": True},
                                },
                                "iperf-client": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "minstreams": 1,
                                    "maxstreams": 16,
                                    "defaults": {"onetime": True, "streams": 1},
                                },
                                "fdt-client": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "minstreams": 1,
                                    "maxstreams": 16,
                                    "defaults": {"onetime": True, "streams": 1},
                                },
                                "fdt-server": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "minport": 42000,
                                    "maxports": 2000,
                                    "defaults": {"onetime": True},
                                },
                                "ethr-server": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "minport": 44000,
                                    "maxports": 2000,
                                    "defaults": {"onetime": True},
                                },
                                "ethr-client": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "minstreams": 1,
                                    "maxstreams": 16,
                                    "defaults": {"onetime": True, "streams": 1},
                                },
                                "rapid-ping": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "maxmtu": 9000,
                                    "mininterval": 0.2,
                                    "maxtimeout": 3600,
                                    "defaults": {"packetsize": 64},
                                },
                                "rapid-pingnet": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "maxtimeout": 600,
                                    "maxcount": 100,
                                    "defaults": {"onetime": True, "count": 10, "timeout": 5},
                                },
                                "arp-table": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "defaults": {"onetime": True},
                                },
                                "tcpdump": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "defaults": {"onetime": True},
                                },
                                "traceroute": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "defaults": {"onetime": True},
                                },
                                "traceroutenet": {
                                    "deftime": 600,
                                    "maxruntime": 86400,
                                    "defaults": {"onetime": True},
                                },
                            },
                            "prefixes": {
                                "mrs": "http://schemas.ogf.org/mrs/2013/12/topology#",
                                "nml": "http://schemas.ogf.org/nml/2013/03/base#",
                                "owl": "http://www.w3.org/2002/07/owl#",
                                "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                                "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
                                "schema": "http://schemas.ogf.org/nml/2012/10/ethernet",
                                "sd": "http://schemas.ogf.org/nsi/2013/12/services/definition#",
                                "site": "urn:ogf:network",
                                "xml": "http://www.w3.org/XML/1998/namespace#",
                                "xsd": "http://www.w3.org/2001/XMLSchema#",
                            },
                            "servicedefinitions": {
                                "debugip": "http://services.ogf.org/nsi/2019/08/descriptions/config-debug-ip",
                                "globalvlan": "http://services.ogf.org/nsi/2019/08/descriptions/global-vlan-exclusion",
                                "multipoint": "http://services.ogf.org/nsi/2018/06/descriptions/l2-mp-es",
                                "l3bgpmp": "http://services.ogf.org/nsi/2019/08/descriptions/l3-bgp-mp",
                            },
                            "snmp": {
                                "mibs": [
                                    "ifDescr",
                                    "ifType",
                                    "ifMtu",
                                    "ifAdminStatus",
                                    "ifOperStatus",
                                    "ifHighSpeed",
                                    "ifAlias",
                                    "ifHCInOctets",
                                    "ifHCOutOctets",
                                    "ifInDiscards",
                                    "ifOutDiscards",
                                    "ifInErrors",
                                    "ifOutErrors",
                                    "ifHCInUcastPkts",
                                    "ifHCOutUcastPkts",
                                    "ifHCInMulticastPkts",
                                    "ifHCOutMulticastPkts",
                                    "ifHCInBroadcastPkts",
                                    "ifHCOutBroadcastPkts",
                                ]
                            },
                        }
                    }
                },
            },
            404: {
                "description": "Frontend configuration file not found",
                "content": {"application/json": {"example": {"detail": "Frontend configuration file not found for site"}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getfeconfig(
    request: Request,
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Get frontend configuration in JSON format for the given site.
    - Returns frontend configuration as JSON if found, else 404 if file is missing.
    """
    if not deps.get("config", {}).getraw("MAIN"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Frontend configuration file not found for site",
        )
    return APIResponse.genResponse(request, deps["config"]["MAIN"])


# =========================================================
# /api/{sitename}/frontend/getswitchdata
# =========================================================


@router.get(
    "/{sitename}/frontend/getswitchdata",
    summary="Get Switch Data",
    description=("Returns switch data stored in the database for the specified site."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "Returns switch data stored in the database for the specified site.",
                "content": {
                    "application/json": {
                        "example": [
                            {
                                "id": 2,
                                "sitename": "T9_US_JUSTASDEV",
                                "device": "fake1",
                                "insertdate": 1752233655,
                                "updatedate": 1753030607,
                                "output": '{"event_data": {"res": {"ansible_facts": {"ansible_net_interfaces": {"Pc500": {}, "Pc502": {}}}}}}',
                            },
                            {
                                "id": 1,
                                "sitename": "T2_US_UCSD_OASIS",
                                "device": "oasis",
                                "insertdate": 1752197919,
                                "updatedate": 1752231421,
                                "output": '{"event_data": {"res": {"ansible_facts": {"ansible_net_interfaces": {"6_3_1": {}, "6_3_2": {}, "Pc459": {}, "Pc500": {}, "Pc502": {}, "Pc701": {}}}}}}',
                            },
                        ]
                    }
                },
            },
            404: {
                "description": "Not Found. Possible Reasons:\n - No sites configured in the system\n - No switch data available for the specified site.",
                "content": {
                    "application/json": {
                        "example": {
                            "no_sites": {"detail": "Site <sitename> is not configured in the system. Please check the request and configuration."},
                            "no_switch_data": {"detail": "No switch data available for the specified site."},
                        }
                    }
                },
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getswitchdata(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to retrieve the switch data for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    limit: int = Query(
        LIMIT_DEFAULT,
        description=f"The maximum number of results to return. Defaults to {LIMIT_DEFAULT}.",
        ge=LIMIT_MIN,
        le=LIMIT_MAX,
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("limit")),
):
    """
    Get switch data from the database of all registered switches.
    - Returns a list of switches with their information.
    """
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, deps["dbI"].get("switch", orderby=["updatedate", "DESC"], limit=limit))


# =========================================================
# /api/{sitename}/frontend/activedeltas
# =========================================================


@router.get(
    "/{sitename}/frontend/activedeltas",
    summary="Get Active Deltas",
    description=("Returns the most recent active delta information from the database. This includes all parsed information from Submitted deltas and their current state."),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "Returns the most recent active delta information. This includes all parsed information from Submitted deltas and their current state.",
                "content": {
                    "application/json": {
                        "example": {
                            "id": 1,
                            "insertdate": 1752198423,
                            "updatedate": 1753031057,
                            "output": {
                                "singleport": {},
                                "vsw": {},
                                "rst": {},
                                "usedIPs": {"deltas": {}, "system": {}},
                                "usedVLANs": {"deltas": {}, "system": {}},
                            },
                        }
                    }
                },
            },
            404: {
                "description": "No site configured in the system.",
                "content": {"application/json": {"example": {"detail": "No site configured in the system."}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getactivedeltas(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to retrieve the active deltas for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Get active delta data from the database.
    - Returns a list of active deltas with their information.
    """
    checkSite(deps, sitename)
    activeDeltas = deps["dbI"].get("activeDeltas", orderby=["insertdate", "DESC"], limit=1)
    if activeDeltas:
        activeDeltas = activeDeltas[0]
        activeDeltas["output"] = evaldict(activeDeltas["output"])
    else:
        activeDeltas = {"output": {}}
    return APIResponse.genResponse(request, activeDeltas)


# =========================================================
# /api/{sitename}/frontend/qosdata
# =========================================================
@router.get(
    "/{sitename}/frontend/qosdata",
    summary="Get QoS Data",
    description=(
        "Returns QoS statistics for all IPv6 ranges. This includes the maximum throughput for each range based on the configured QoS policies and interface capabilities, usage. Used in calculating QoS parameters for the host."
    ),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "QoS data successfully returned.",
                "content": {"application/json": {"TODO": "ADD OUTPUT EXAMPLE HERE"}},
            },
            404: {
                "description": "Not Found. Possible Reasons:\n - No sites configured in the system.",
                "content": {"application/json": {"example": {"no_sites": {"detail": "Site <sitename> is not configured in the system. Please check the request and configuration."}}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getqosdata(  # pylint: disable=too-many-locals
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to retrieve the QoS data for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    limit: int = Query(
        LIMIT_DEFAULT,
        description=f"The maximum number of hosts to lookup. Defaults to {LIMIT_DEFAULT}.",
        ge=LIMIT_MIN,
        le=LIMIT_MAX,
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("limit")),
):
    """
    Get QoS data from the database.
    - Returns a list of QoS data with their information.
    """
    checkSite(deps, sitename)
    # pylint: disable=too-many-nested-blocks
    hosts = deps["dbI"].get("hosts", orderby=["updatedate", "DESC"], limit=limit)
    now = getUTCnow()
    hostqos = hostQoSUsed(_hostQoSState(deps), now, now + 1)
    out = {}
    for host in hosts:
        if host.get("updatedate", 0) and (int(host["updatedate"]) + SERVICE_DOWN_TIMEOUT) < getUTCnow():
            print(f"Host {host.get('hostname', 'null')} did not update state for {SERVICE_DOWN_TIMEOUT} , skipping QoS data calculation for it.")
            continue
        if not host.get("hostinfo", ""):
            print(f"Host {host.get('hostname', 'null')} does not have hostinfo, skipping QoS data calculation for it.")
            continue
        tmpH = getFileContentAsJson(host.get("hostinfo", ""))
        tmpInf = tmpH.get("Summary", {}).get("config", {}).get("qos", {}).get("interfaces", {})
        if not tmpInf:
            continue
        for _intf, intfDict in tmpInf.items():
            maxThrg = tmpH.get("NetInfo", {}).get("interfaces", {}).get(intfDict["master_intf"], {}).get("bwParams", {}).get("maximumCapacity", None)
            if maxThrg:
                # The Agent sizes L3 classes against the NIC minus host QoS commits; the totals must use the same budget.
                maxThrg = max(int(maxThrg) - hostqos.get((host.get("hostname"), intfDict["master_intf"]), 0), 0)
                for ipkey in ["ipv4", "ipv6"]:
                    tmpIP = intfDict.get(f"{ipkey}_range", None)
                    if isinstance(tmpIP, list):
                        for ipaddr in tmpIP:
                            out.setdefault(ipaddr, 0)
                            out[ipaddr] += maxThrg
                    elif tmpIP:
                        out.setdefault(tmpIP, 0)
                        out[tmpIP] += maxThrg
            else:
                print(f"QoS Configure for {intfDict['master_intf']} {host.get('hostname', 'null')}, but it is not defined in agent config. Misconfig.")
    return APIResponse.genResponse(request, [out])


# =========================================================
# /api/{sitename}/frontend/hostqos
# =========================================================
@router.get(
    "/{sitename}/frontend/hostqos",
    summary="Get host QoS classes of a host",
    description=(
        "Returns the started host QoS classes that land on the NICs of the host, with the host's share of commit and max in Mbit/s, "
        "the prefixes carried by that NIC and the state the host last reported. Used by the Agent to write its FireQOS classes."
    ),
    tags=["Frontend"],
    responses={
        **{
            200: {
                "description": "Host QoS classes of the host (empty list when none).",
                "content": {
                    "application/json": {
                        "example": [
                            {
                                "uri": "urn:ogf:network:example.org:2026:service+hostqos:conn+local+1234:qos+atlas",
                                "name": "atlas",
                                "intf": "enp65s0f0np0",
                                "commit": 32000,
                                "max": 100000,
                                "prefixes": ["2001:db8:10:1::/64"],
                                "state": "activated",
                            }
                        ]
                    }
                },
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def gethostqos(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    hostname: str = Query(..., max_length=255, description="The host to return the classes for."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("hostname")),
):
    """Return the host QoS classes of one host."""
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, hostShares(_hostQoSState(deps), hostname))


def _hostQoSState(deps):
    """Return a SiteState with all hosts (hostinfo parsed) and the newest activeDeltas output."""
    hosts = {}
    for host in deps["dbI"].get("hosts"):
        try:
            hosts[host["hostname"]] = {**host, "hostinfo": getFileContentAsJson(host.get("hostinfo", ""))}
        except (OSError, ValueError):
            continue
    rows = deps["dbI"].get("activeDeltas", orderby=["insertdate", "DESC"], limit=1)
    return hostsState(hosts, evaldict(rows[0]["output"]) if rows else {}, getUTCnow())


# =========================================================
# /api/{sitename}/frontend/qosstats
# =========================================================
QOS_STATS_FILE = "qosstats.json"
QOS_COUNTERS = ("bytes", "packets", "drops", "overlimits", "requeues")
QOS_LABELS = ("interface", "device", "direction", "name", "classid", "uri")


class QoSClassStat(BaseModel):
    """Counters of one FireQOS class on a host."""

    model_config = ConfigDict(extra="forbid")
    interface: str = Field(pattern=r"^[A-Za-z0-9_.:@-]{1,32}$")
    device: str = Field(pattern=r"^[A-Za-z0-9_.:@-]{1,32}$")
    direction: Literal["input", "output"]
    name: str = Field(pattern=r"^[A-Za-z0-9_./-]{1,64}$")
    classid: str = Field(pattern=r"^[0-9a-f]{1,4}:[0-9a-f]{1,4}$")
    uri: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:+/%=-]{1,512}$")
    commit_mbit: int | None = Field(default=None, ge=0)
    max_mbit: int | None = Field(default=None, ge=0)
    bytes: int = Field(default=0, ge=0)
    packets: int = Field(default=0, ge=0)
    drops: int = Field(default=0, ge=0)
    overlimits: int = Field(default=0, ge=0)
    requeues: int = Field(default=0, ge=0)


class QoSStats(BaseModel):
    """FireQOS class counters of one host, as the Agent read them."""

    model_config = ConfigDict(extra="forbid")
    time: int = Field(ge=0)
    classes: list[QoSClassStat] = Field(max_length=4096)


def _qosStatsFile(row):
    """Return the counters file of a hosts row (next to its hostinfo file), or None when the row has no hostinfo."""
    return os.path.join(os.path.dirname(row["hostinfo"]), QOS_STATS_FILE) if row.get("hostinfo") else None


def _promValue(value):
    """Escape a Prometheus label value."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _promLabels(hostname, cls):
    """Return the Prometheus label set of one class."""
    labels = {"hostname": hostname, **{("class" if key == "name" else key): cls.get(key) or "" for key in QOS_LABELS}}
    return ",".join(f'{key}="{_promValue(val)}"' for key, val in labels.items())


def qosStatsPrometheus(docs):
    """Render host counter documents as Prometheus text: a counter per tc statistic, commit and max gauges, and the read time per host."""
    lines = []
    for key in QOS_COUNTERS:
        lines += [f"# HELP siterm_qos_class_{key}_total FireQOS class {key} from tc -s.", f"# TYPE siterm_qos_class_{key}_total counter"]
        lines += [f"siterm_qos_class_{key}_total{{{_promLabels(doc['hostname'], cls)}}} {int(cls.get(key, 0))}" for doc in docs for cls in doc.get("classes", [])]
    for key in ("commit_mbit", "max_mbit"):
        lines += [f"# HELP siterm_qos_class_{key} FireQOS class {key.split('_', maxsplit=1)[0]} in Mbit/s.", f"# TYPE siterm_qos_class_{key} gauge"]
        lines += [f"siterm_qos_class_{key}{{{_promLabels(doc['hostname'], cls)}}} {int(cls[key])}" for doc in docs for cls in doc.get("classes", []) if cls.get(key) is not None]
    lines += ["# HELP siterm_qos_stats_time_seconds When the Agent read the counters (UTC epoch).", "# TYPE siterm_qos_stats_time_seconds gauge"]
    lines += [f'siterm_qos_stats_time_seconds{{hostname="{_promValue(doc["hostname"])}"}} {int(doc.get("time", 0))}' for doc in docs]
    return "\n".join(lines) + "\n"


@router.put(
    "/{sitename}/frontend/qosstats/{hostname}",
    summary="Upload FireQOS class counters of a host. THIS IS INTERNAL API CALL FOR AGENTS.",
    description="Replaces the stored counters of the host with this upload. Only the latest upload is kept, as a file next to the host's hostinfo.",
    tags=["Frontend"],
    responses={
        200: {"description": "Counters stored.", "content": {"application/json": {"example": {"status": "UPDATED"}}}},
        404: {"description": "The host is not known to the Frontend.", "content": {"application/json": {"example": {"detail": "Host dtn1 is not known. Register it with POST /hosts first."}}}},
        **DEFAULT_RESPONSES,
    },
)
async def putqosstats(
    request: Request,
    item: QoSStats,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    hostname: str = Path(..., max_length=255, description="The host the counters belong to."),
    deps=Depends(apiWriteDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Store the latest FireQOS class counters of a host."""
    checkSite(deps, sitename)
    rows = deps["dbI"].get("hosts", limit=1, search=[["hostname", hostname]])
    fname = _qosStatsFile(rows[0]) if rows else None
    if not fname:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Host {hostname} is not known. Register it with POST /hosts first.")
    dumpFileContentAsJson(fname, {"hostname": hostname, "received": getUTCnow(), **item.model_dump()})
    return APIResponse.genResponse(request, {"status": "UPDATED"})


@router.get(
    "/{sitename}/frontend/qosstats",
    summary="Get the latest FireQOS class counters",
    description=(
        "Returns the latest counters each host uploaded: per FireQOS class its interface, device, direction, class name and tc handle, "
        "the host QoS class URI for host QoS classes, commit and max in Mbit/s, and bytes, packets, drops, overlimits and requeues. "
        "Filter with `hostname`. `format=prometheus` returns the same data in the Prometheus text format."
    ),
    tags=["Frontend"],
    responses={
        200: {
            "description": "Latest counters per host.",
            "content": {
                "application/json": {
                    "example": [
                        {
                            "hostname": "dtn1.example.org",
                            "time": 1798000000,
                            "received": 1798000001,
                            "classes": [
                                {
                                    "interface": "enp1-output",
                                    "device": "enp1",
                                    "direction": "output",
                                    "name": "hq0",
                                    "classid": "1:11",
                                    "uri": "urn:ogf:network:example.org:2026:service+hostqos:conn+local+1234:qos+atlas",
                                    "commit_mbit": 32000,
                                    "max_mbit": 100000,
                                    "bytes": 123456789,
                                    "packets": 98765,
                                    "drops": 0,
                                    "overlimits": 12,
                                    "requeues": 0,
                                }
                            ],
                        }
                    ]
                },
                CONTENT_TYPE_LATEST: {},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getqosstats(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    hostname: str | None = Query(None, max_length=255, description="Only this host."),
    format: Literal["json", "prometheus"] = Query("json", description="json, or prometheus for the Prometheus text format."),  # pylint: disable=redefined-builtin
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("hostname", "format")),
):
    """Return the latest FireQOS class counters of all hosts or one host."""
    checkSite(deps, sitename)
    rows = deps["dbI"].get("hosts", search=[["hostname", hostname]]) if hostname else deps["dbI"].get("hosts")
    docs = [doc for row in sorted(rows, key=lambda row: row["hostname"]) if (fname := _qosStatsFile(row)) and (doc := getFileContentAsJson(fname))]
    if format == "prometheus":
        return Response(content=qosStatsPrometheus(docs), media_type=CONTENT_TYPE_LATEST)
    return APIResponse.genResponse(request, docs)
