#!/usr/bin/env python3
# pylint: disable=line-too-long
"""
QoS Stop API Calls
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2026 ESnet
@License                : Apache License, Version 2.0
Date                    : 2026/12/01
"""

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from pydantic import BaseModel, Field, constr
from SiteFE.REST.dependencies import (
    DEFAULT_RESPONSES,
    APIResponse,
    apiAdminDeps,
    apiReadDeps,
    checkSite,
    forbidExtraQueryParams,
)
from SiteRMLibs.DefaultParams import QOS_STOP_DEFAULT, QOS_STOP_MAX
from SiteRMLibs.MainUtilities import getstartupconfig, getUTCnow

router = APIRouter()

startupConfig = getstartupconfig()

# =========================================================
# /api/{sitename}/qosstop
# =========================================================


class QoSStopItem(BaseModel):
    """QoS Stop Item Model."""

    # pylint: disable=too-few-public-methods
    reason: constr(strip_whitespace=True, min_length=1, max_length=255)
    runtime: int = Field(
        default=QOS_STOP_DEFAULT,
        ge=1,
        le=QOS_STOP_MAX,
        description=f"Seconds the QoS stop stays in effect. Defaults to {QOS_STOP_DEFAULT}, maximum {QOS_STOP_MAX}.",
    )


def getactiveqosstop(dbI, sitename):
    """Return the QoS stop in effect for the site, or an empty dict."""
    stops = dbI.get(
        "qosstop",
        search=[["sitename", sitename], ["endtime", ">", getUTCnow()]],
        orderby=["endtime", "desc"],
        limit=1,
    )
    return stops[0] if stops else {}


# GET
# ---------------------------------------------------------
@router.get(
    "/{sitename}/qosstop",
    summary="Get QoS Stop",
    description=("Returns the QoS stop in effect for the site, or an empty object. Agents poll this to decide whether to apply QoS."),
    tags=["QoS Stop"],
    responses={
        **{
            200: {
                "description": "QoS stop state retrieved successfully.",
                "content": {"application/json": {"example": {"sitename": "T2_US_SDSC", "reason": "Throughput testing", "requestedby": "admin", "endtime": 1764700000}}},
            }
        },
        **DEFAULT_RESPONSES,
    },
)
async def getqosstop(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to retrieve the QoS stop for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Get the QoS stop in effect for the site."""
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, getactiveqosstop(deps["dbI"], sitename))


# POST
# ---------------------------------------------------------
@router.post(
    "/{sitename}/qosstop",
    summary="Record QoS Stop",
    description=(f"Records a site wide QoS stop. Admin only. Expires after runtime seconds (default {QOS_STOP_DEFAULT}, maximum {QOS_STOP_MAX}). Replaces any stop already in effect."),
    tags=["QoS Stop"],
    responses={
        **{
            200: {
                "description": "QoS stop recorded successfully.",
                "content": {"application/json": {"example": {"Status": "Recorded", "DB": {"sitename": "T2_US_SDSC", "endtime": 1764700000}}}},
            }
        },
        **DEFAULT_RESPONSES,
    },
)
async def recordqosstop(
    request: Request,
    item: QoSStopItem,
    sitename: str = Path(
        ...,
        description="The site name to record the QoS stop for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiAdminDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Record a site wide QoS stop."""
    checkSite(deps, sitename)
    userInfo = deps["user"].get("user_info", {})
    deps["dbI"].delete("qosstop", [["sitename", sitename]])
    dbOut = {
        "sitename": sitename,
        "reason": item.reason,
        "requestedby": userInfo.get("preferred_username") or userInfo.get("sub", "unknown"),
        "insertdate": getUTCnow(),
        "endtime": getUTCnow() + item.runtime,
    }
    deps["dbI"].insert("qosstop", [dbOut])
    return APIResponse.genResponse(request, {"Status": "Recorded", "DB": dbOut})


# DELETE
# ---------------------------------------------------------
@router.delete(
    "/{sitename}/qosstop",
    summary="Remove QoS Stop",
    description=("Removes the QoS stop in effect for the site. Admin only. Agents reapply QoS on their next run."),
    tags=["QoS Stop"],
    responses={
        **{
            200: {
                "description": "QoS stop removed successfully.",
                "content": {"application/json": {"example": {"Status": "Removed"}}},
            },
            404: {
                "description": "Not Found",
                "content": {"application/json": {"example": {"detail": "No QoS stop in effect for site T2_US_SDSC."}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def deleteqosstop(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to remove the QoS stop for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiAdminDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Remove the QoS stop in effect for the site."""
    checkSite(deps, sitename)
    if not getactiveqosstop(deps["dbI"], sitename):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No QoS stop in effect for site {sitename}.",
        )
    deps["dbI"].delete("qosstop", [["sitename", sitename]])
    return APIResponse.genResponse(request, {"Status": "Removed"})
