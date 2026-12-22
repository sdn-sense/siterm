#!/usr/bin/env python3
# pylint: disable=line-too-long
"""
Admin controlled host QoS (FireQOS) API Calls
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2026 ESnet
@License                : Apache License, Version 2.0
Date                    : 2026/12/17
"""

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, Field, StrictBool, constr, field_validator
from sqlalchemy.exc import IntegrityError

from SiteFE.REST.dependencies import (
    DEFAULT_RESPONSES,
    APIResponse,
    apiAdminDeps,
    apiWriteDeps,
    checkSite,
    forbidExtraQueryParams,
)
from SiteRMLibs.CustomExceptions import WrongInputError
from SiteRMLibs.DBModels import QoSPolicy, QoSStatus
from SiteRMLibs.DefaultParams import LIMIT_DEFAULT, LIMIT_MAX, LIMIT_MIN
from SiteRMLibs.MainUtilities import getFileContentAsJson, getstartupconfig, getUTCnow
from SiteRMLibs.QoSValidator import (
    MAX_CONFIG_SIZE,
    QoSValidationError,
    validateQoSConfig,
)

router = APIRouter()

startupConfig = getstartupconfig()

STATES = ("pending", "applied", "failed", "disabled")
POLICY_FIELDS = ("version", "enabled", "config", "author", "insertdate")
HostName = constr(strip_whitespace=True, min_length=1, max_length=255)
MAX_ERROR = 4000  # the Agent cuts its error text to the same size
MAX_APPLIED = 1048576  # serialized size of the "applied" report

# =========================================================
# /api/{sitename}/qos
# =========================================================


class QoSApplyItem(BaseModel):
    """Admin request to apply a FireQOS config to hosts."""

    # pylint: disable=too-few-public-methods
    hostnames: List[HostName] = Field(..., min_length=1, description='Host names, or ["*"] for every registered host.')
    config: str = Field(..., max_length=MAX_CONFIG_SIZE, description="FireQOS text. Only a validated subset is accepted.")
    baseversion: int = Field(..., ge=0, description="Policy version the editor started from. Highest version over the targeted hosts.")


class QoSStateItem(BaseModel):
    """Admin request to enable or disable the latest policy on hosts."""

    # pylint: disable=too-few-public-methods
    hostnames: List[HostName] = Field(..., min_length=1, description='Host names, or ["*"] for every host that has a policy.')
    enabled: StrictBool


class QoSStatusItem(BaseModel):
    """Status the Agent reports for a policy version."""

    # pylint: disable=too-few-public-methods
    version: int = Field(..., ge=1)
    state: str
    error: Optional[str] = Field(None, max_length=MAX_ERROR)
    applied: Optional[Dict[str, Any]] = None

    @field_validator("applied")
    @classmethod
    def _boundApplied(cls, value):
        if value is not None and len(json.dumps(value)) > MAX_APPLIED:
            raise ValueError(f"applied is larger than {MAX_APPLIED} bytes")
        return value


def latestPolicy(dbI, hostname):
    """Return the newest policy row of a host or None."""
    rows = dbI.get("qospolicies", search=[["hostname", hostname]], orderby=["version", "desc"], limit=1)
    return rows[0] if rows else None


def policyOut(row):
    """Policy row as returned to clients."""
    return {key: row[key] for key in POLICY_FIELDS}


def statusOut(row):
    """Status row as returned to clients."""
    if not row:
        return None
    return {"version": row["version"], "state": row["state"], "error": row["error"] or None, "applied": row["applied"], "updatedate": row["updatedate"]}


def upsertStatus(session, hostname, version, state, **report):
    """Create or update the status row of a host inside the caller's transaction."""
    error, applied = report.get("error"), report.get("applied")
    row = session.query(QoSStatus).filter_by(hostname=hostname).first()
    # Rules on the host did not change while pending or failed, so keep showing what is applied there.
    if applied is None and state in ("pending", "failed") and row:
        applied = row.applied
    if not row:
        row = QoSStatus(hostname=hostname)
        session.add(row)
    row.version, row.state, row.error, row.applied, row.updatedate = version, state, error, applied, getUTCnow()


def setStatus(dbI, hostname, version, state, **report):
    """Set the status row of a host in one transaction. A concurrent first insert loses on the unique hostname, so retry once as an update."""
    for attempt in (1, 2):
        try:
            with dbI.db.session() as session:
                upsertStatus(session, hostname, version, state, **report)
                session.flush()
            return
        except IntegrityError:
            if attempt == 2:
                raise


def resolveHosts(dbI, hostnames):
    """Resolve requested host names ("*" is every registered host) to host rows. Unknown name is a 404."""
    if "*" in hostnames:
        rows = dbI.get("hosts")
    else:
        rows = []
        for name in dict.fromkeys(hostnames):
            found = dbI.get("hosts", search=[["hostname", name]], limit=1)
            if not found:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Host {name} is not registered.")
            rows.append(found[0])
    unique = {row["hostname"]: row for row in rows}
    if not unique:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No hosts found in the database.")
    return list(unique.values())


def hostDevices(host):
    """Device name -> capacity in mbit the admin may commit (portSpeed - reservedCapacity), from the host's last report."""
    # hostinfo is written by the Agent (any write client), so a malformed report means "no devices", never a 500.
    try:
        interfaces = getFileContentAsJson(host.get("hostinfo", "")).get("NetInfo", {}).get("interfaces", {})
        out = {}
        for name, intf in interfaces.items():
            params = intf.get("bwParams") or {}
            if "portSpeed" in params:
                out[name] = max(0, int(params["portSpeed"]) - int(params.get("reservedCapacity", 0)))
    except (ValueError, TypeError, AttributeError, WrongInputError, OSError):
        return {}
    return out


def authorOf(deps):
    """User that made the request."""
    userInfo = deps["user"].get("user_info", {})
    return userInfo.get("preferred_username") or userInfo.get("sub", "unknown")


def writePolicies(dbI, hostnames, latest, author, getPolicy, failed=None):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Insert the next version for each host and set its status in ONE transaction: a lost race (409) leaves no host changed.
    getPolicy(hostname) returns (enabled, config). failed maps hostname -> Frontend validation error, shown as failed instead of pending."""
    failed = failed or {}
    versions = {}
    try:
        with dbI.db.session() as session:
            for hostname in hostnames:
                version = (latest[hostname]["version"] if latest.get(hostname) else 0) + 1
                enabled, config = getPolicy(hostname)
                session.add(QoSPolicy(hostname=hostname, version=version, enabled=enabled, config=config, author=author, insertdate=getUTCnow()))
                upsertStatus(session, hostname, version, "failed" if hostname in failed else "pending", error=failed.get(hostname))
                versions[hostname] = version
            session.flush()
    except IntegrityError as ex:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="QoS policy was changed by someone else. Nothing was applied. Reload and retry.") from ex
    return versions


# GET
# ---------------------------------------------------------
@router.get(
    "/{sitename}/qos",
    summary="List host QoS",
    description="Latest QoS policy and Agent status for every registered host that has a policy. Admin only.",
    tags=["QoS"],
    responses={
        **{
            200: {
                "description": "QoS policies retrieved successfully.",
                "content": {
                    "application/json": {
                        "example": {
                            "hosts": [
                                {
                                    "hostname": "node1.example.org",
                                    "version": 3,
                                    "enabled": True,
                                    "config": "interface eth0 world-out output rate 100gbit\n  class atlas commit 32gbit max 100gbit\n    match6 dst 2001:db8:1::/64\n",
                                    "author": "admin",
                                    "insertdate": 1764700000,
                                    "status": {"version": 3, "state": "applied", "error": None, "applied": {"admin": "", "tc": {}, "committed": {"eth0": 32000}}, "updatedate": 1764700010},
                                }
                            ]
                        }
                    }
                },
            }
        },
        **DEFAULT_RESPONSES,
    },
)
async def getqoslist(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    deps=Depends(apiAdminDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """List hosts with their latest policy and status."""
    checkSite(deps, sitename)
    dbI = deps["dbI"]
    statuses = {row["hostname"]: row for row in dbI.get("qosstatus")}
    out = []
    for host in sorted({row["hostname"] for row in dbI.get("hosts")}):
        policy = latestPolicy(dbI, host)
        if policy:
            out.append({"hostname": host, **policyOut(policy), "status": statusOut(statuses.get(host))})
    return APIResponse.genResponse(request, {"hosts": out})


# PUT (apply to hosts)
# ---------------------------------------------------------
@router.put(
    "/{sitename}/qos",
    summary="Apply host QoS",
    description=(
        "Validates a FireQOS config against the devices of every targeted host and writes a new policy version per host, status pending. "
        'With hostnames ["*"] a host that fails validation gets status failed with the error and the others are applied. '
        "Admin only. 409 if baseversion is not the current version (highest over the targeted hosts), 400 with the line number if the config is invalid."
    ),
    tags=["QoS"],
    responses={
        **{
            200: {"description": "Policies recorded.", "content": {"application/json": {"example": {"Status": "Recorded", "Versions": {"node1.example.org": 4}, "Failed": {}}}}},
            400: {"description": "Invalid config", "content": {"application/json": {"example": {"detail": "node1.example.org: line 3: unknown keyword 'foo'"}}}},
            404: {"description": "Host not found", "content": {"application/json": {"example": {"detail": "Host node1.example.org is not registered."}}}},
            409: {"description": "Stale baseversion", "content": {"application/json": {"example": {"detail": "QoS policy was changed by someone else (current version 4). Reload and retry."}}}},
        },
        **DEFAULT_RESPONSES,
    },
)
async def applyqos(
    request: Request,
    item: QoSApplyItem,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    deps=Depends(apiAdminDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Validate and record a new policy version for each targeted host."""
    checkSite(deps, sitename)
    dbI = deps["dbI"]
    hosts = resolveHosts(dbI, item.hostnames)
    latest = {host["hostname"]: latestPolicy(dbI, host["hostname"]) for host in hosts}
    current = max((row["version"] for row in latest.values() if row), default=0)
    if item.baseversion != current:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"QoS policy was changed by someone else (current version {current}). Reload and retry.")
    failed = {}
    for host in hosts:
        try:
            validateQoSConfig(item.config, hostDevices(host))
        except QoSValidationError as ex:
            failed[host["hostname"]] = f"{ex}"
    # An explicit host list is all or nothing. For "*" a host that does not fit (other NIC names, stale report) shows a failed row
    # and the rest are applied, unless the config is invalid everywhere.
    if failed and ("*" not in item.hostnames or len(failed) == len(hosts)):
        hostname, error = next(iter(failed.items()))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{hostname}: {error}")
    versions = writePolicies(dbI, list(latest), latest, authorOf(deps), lambda _hostname: (True, item.config), failed)
    return APIResponse.genResponse(request, {"Status": "Recorded", "Versions": versions, "Failed": failed})


# PUT (enable or disable)
# ---------------------------------------------------------
@router.put(
    "/{sitename}/qos/state",
    summary="Enable or disable host QoS",
    description="Writes a new policy version with the latest config and the given enabled flag, status pending. Admin only. Disable removes only the admin section on the host.",
    tags=["QoS"],
    responses={
        **{
            200: {"description": "Policies recorded.", "content": {"application/json": {"example": {"Status": "Recorded", "Versions": {"node1.example.org": 5}}}}},
            404: {"description": "Host not found or has no policy yet", "content": {"application/json": {"example": {"detail": "Host node1.example.org has no QoS policy yet."}}}},
        },
        **DEFAULT_RESPONSES,
    },
)
async def setqosstate(
    request: Request,
    item: QoSStateItem,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    deps=Depends(apiAdminDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Record a new version with the same config and a new enabled flag."""
    checkSite(deps, sitename)
    dbI = deps["dbI"]
    hosts = resolveHosts(dbI, item.hostnames)
    latest = {}
    for host in hosts:
        policy = latestPolicy(dbI, host["hostname"])
        if policy:
            latest[host["hostname"]] = policy
        elif "*" not in item.hostnames:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Host {host['hostname']} has no QoS policy yet.")
    if not latest:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No host has a QoS policy yet.")
    versions = writePolicies(dbI, list(latest), latest, authorOf(deps), lambda hostname: (item.enabled, latest[hostname]["config"]))
    return APIResponse.genResponse(request, {"Status": "Recorded", "Versions": versions})


# GET (one host)
# ---------------------------------------------------------
@router.get(
    "/{sitename}/qos/{hostname}",
    summary="Get host QoS",
    description="Latest policy, Agent status and policy history (newest first) of a host. Admin only.",
    tags=["QoS"],
    responses={
        **{200: {"description": "QoS retrieved successfully."}},
        **DEFAULT_RESPONSES,
    },
)
async def getqoshost(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    hostname: str = Path(..., description="Host name."),
    limit: int = Query(LIMIT_DEFAULT, description=f"Maximum number of history entries. Defaults to {LIMIT_DEFAULT}.", ge=LIMIT_MIN, le=LIMIT_MAX),
    deps=Depends(apiAdminDeps),
    _forbid=Depends(forbidExtraQueryParams("limit")),
):
    """Latest policy, status and history of one host."""
    checkSite(deps, sitename)
    dbI = deps["dbI"]
    history = dbI.get("qospolicies", search=[["hostname", hostname]], orderby=["version", "desc"], limit=limit)
    state = dbI.get("qosstatus", search=[["hostname", hostname]], limit=1)
    return APIResponse.genResponse(
        request,
        {"hostname": hostname, "policy": policyOut(history[0]) if history else None, "status": statusOut(state[0]) if state else None, "history": [policyOut(row) for row in history]},
    )


# Agent side
# ---------------------------------------------------------
@router.get(
    "/{sitename}/qos/{hostname}/desired",
    summary="Get desired host QoS. THIS IS INTERNAL API CALL FOR AGENTS.",
    description="Policy the Agent of the host has to apply. Version 0, disabled and empty config when the host has no policy.",
    tags=["QoS"],
    responses={
        **{200: {"description": "Desired state.", "content": {"application/json": {"example": {"version": 3, "enabled": True, "config": "interface eth0 ..."}}}}},
        **DEFAULT_RESPONSES,
    },
)
async def getqosdesired(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    hostname: str = Path(..., description="Host name."),
    deps=Depends(apiWriteDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Desired QoS of a host."""
    checkSite(deps, sitename)
    policy = latestPolicy(deps["dbI"], hostname)
    if not policy:
        return APIResponse.genResponse(request, {"version": 0, "enabled": False, "config": ""})
    return APIResponse.genResponse(request, {"version": policy["version"], "enabled": policy["enabled"], "config": policy["config"]})


@router.put(
    "/{sitename}/qos/{hostname}/status",
    summary="Report host QoS status. THIS IS INTERNAL API CALL FOR AGENTS.",
    description=(
        "The Agent reports the state of a policy version. Ignored if the version is older than the latest policy, 400 if newer or the state is unknown. "
        "Known limitation: same trust model as PUT /hosts, the certificate is not matched against hostname."
    ),
    tags=["QoS"],
    responses={
        **{
            200: {"description": "Status recorded or ignored.", "content": {"application/json": {"example": {"Status": "Recorded"}}}},
            400: {"description": "Bad state or version", "content": {"application/json": {"example": {"detail": "Unknown state 'x'."}}}},
        },
        **DEFAULT_RESPONSES,
    },
)
async def putqosstatus(
    request: Request,
    item: QoSStatusItem,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    hostname: str = Path(..., description="Host name."),
    deps=Depends(apiWriteDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Record the state an Agent reports for its policy version."""
    checkSite(deps, sitename)
    if item.state not in STATES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown state '{item.state}'. Allowed: {', '.join(STATES)}.")
    policy = latestPolicy(deps["dbI"], hostname)
    latest = policy["version"] if policy else 0
    if item.version > latest:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Version {item.version} is newer than the latest policy version {latest}.")
    if item.version < latest:
        return APIResponse.genResponse(request, {"Status": "Ignored"})
    setStatus(deps["dbI"], hostname, item.version, item.state, error=item.error, applied=item.applied)
    return APIResponse.genResponse(request, {"Status": "Recorded"})
