#!/usr/bin/env python3
# pylint: disable=line-too-long
"""
Prometheus API Calls
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2025 ESnet
@License                : Apache License, Version 2.0
Date                    : 2025/07/14
"""

import os
import traceback
from typing import Any, Dict
from urllib.parse import urlsplit

import httpx
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field, constr
from SiteFE.REST.dependencies import (
    DEFAULT_RESPONSES,
    APIResponse,
    apiReadDeps,
    apiWriteDeps,
    checkSite,
    forbidExtraQueryParams,
)
from SiteRMLibs.DefaultParams import LIMIT_DEFAULT, LIMIT_MAX, LIMIT_MIN
from SiteRMLibs.MainUtilities import (
    getFileContentAsJson,
    getstartupconfig,
    getUTCnow,
    jsondumps,
)

router = APIRouter()

startupConfig = getstartupconfig()


# =========================================================
# /api/{sitename}/monitoring/prometheus/metrics
# =========================================================
@router.get(
    "/{sitename}/monitoring/prometheus/metrics",
    summary="Get Prometheus Metrics for Site",
    description=("Retrieves service metrics from Prometheus."),
    tags=["Monitoring Metrics"],
    responses={
        **{
            200: {
                "description": "TODO",
                "content": {CONTENT_TYPE_LATEST: {"TODO": "ADD OUTPUT EXAMPLE HERE"}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getprommetrics(
    sitename: str = Path(
        ...,
        description="The site name to retrieve the service metrics for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Get service metrics from Prometheus.
    """
    checkSite(deps, sitename)
    snmpdir = os.path.join(deps["config"].get(sitename, "privatedir"), "SNMPData")
    fname = os.path.join(snmpdir, "snmpinfo.txt")
    if not os.path.exists(fname):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Metrics are not available")
    try:
        with open(fname, "rb") as fd:
            data = fd.read()
        return Response(content=data, media_type=CONTENT_TYPE_LATEST)
    except FileNotFoundError as ex:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Metrics are not available") from ex
    except Exception as ex:
        print(f"Full traceback: {traceback.format_exc()}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve metrics",
        ) from ex


# =========================================================
# /{sitename}/monitoring/prometheus/passthrough/{hostname}
# =========================================================
@router.get(
    "/{sitename}/monitoring/prometheus/passthrough/{hostname}",
    summary="Prometheus monitoring Passthrough",
    description=("This endpoint is a passthrough to a host-level Prometheus output."),
    tags=["Monitoring Metrics"],
    responses={
        **{
            200: {
                "description": "TODO",
                "content": {CONTENT_TYPE_LATEST: {"TODO": "ADD OUTPUT EXAMPLE HERE"}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def prometheuspassthrough(
    sitename: str = Path(
        ...,
        description="The site name to retrieve the Prometheus passthrough for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    hostname: str = Path(..., description="The hostname to retrieve the Prometheus passthrough for."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    This endpoint is a passthrough of host-level Prometheus output.
    """
    checkSite(deps, sitename)
    # Placeholder for actual implementation
    # This should check if the hostname is valid and then forward the request to the appropriate Prometheus endpoint
    hostdata = deps["dbI"].get(
        "hosts",
        orderby=["updatedate", "DESC"],
        limit=1,
        search=[["hostname", hostname]],
    )
    if not hostdata:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Host {hostname} not found")
    hostdata = hostdata[0]
    hostdata["hostinfo"] = getFileContentAsJson(hostdata.get("hostinfo", ""))
    nodeexporter = hostdata.get("hostinfo", {}).get("Summary", {}).get("config", {}).get("general", {}).get("node_exporter", "")
    nodeexporter_passthrough = hostdata.get("hostinfo", {}).get("Summary", {}).get("config", {}).get("general", {}).get("node_exporter_passthrough", False)
    if not nodeexporter or not nodeexporter_passthrough:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Host {hostname} does not have node_exporter passthrough enabled",
        )
    # Check if it starts with http or https. by default use http
    if not nodeexporter.startswith("http"):
        nodeexporter = f"http://{nodeexporter}"
    if not nodeexporter.endswith("/metrics"):
        nodeexporter = f"{nodeexporter}/metrics"
    # node_exporter comes from the Agent report; only proxy to the host this row describes.
    url = urlsplit(nodeexporter)
    if url.scheme not in ("http", "https") or url.username or url.password or (url.hostname or "").lower() not in {hostdata["hostname"].lower(), hostdata["ip"].lower()}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Host {hostname} node_exporter must be an http(s) URL on the host itself",
        )
    # Call node_exporter and return output
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            ret = await client.get(nodeexporter)
            ret.raise_for_status()
    except httpx.RequestError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Error connecting to node_exporter at {nodeexporter}: {e}",
        ) from e
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"node_exporter returned HTTP {e.response.status_code}",
        ) from e
    return Response(content=ret.text, media_type=CONTENT_TYPE_LATEST)


# =========================================================
# /{sitename}/monitoring/stats
# =========================================================
class MonStats(BaseModel):
    """Service Item Model."""

    # pylint: disable=too-few-public-methods
    hostname: constr(strip_whitespace=True, min_length=1, max_length=255)
    output: Dict[str, Any] = Field(default_factory=dict)


@router.get(
    "/{sitename}/monitoring/stats",
    summary="Get Monitoring Statistics for Site",
    description=("Retrieves monitoring statistics for a specific site."),
    tags=["Monitoring Metrics"],
    responses={
        **{
            200: {
                "description": "TODO",
                "content": {"application/json": {"TODO": "ADD OUTPUT EXAMPLE HERE"}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getmonitoringstats(
    request: Request,
    limit: int = Query(
        LIMIT_DEFAULT,
        description=f"The maximum number of results to return. Defaults to {LIMIT_DEFAULT}.",
        ge=LIMIT_MIN,
        le=LIMIT_MAX,
    ),
    sitename: str = Path(
        ...,
        description="The site name to retrieve the monitoring statistics for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("limit")),
):
    """
    Get monitoring statistics for a specific site.
    """
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, deps["dbI"].get("snmpmon", orderby=["updatedate", "DESC"], limit=limit))


@router.post(
    "/{sitename}/monitoring/stats",
    summary="Post Monitoring Statistics for Site",
    description=("Posts monitoring statistics for a specific site."),
    tags=["Monitoring Metrics"],
    responses={
        **{
            200: {
                "description": "TODO",
                "content": {"application/json": {"TODO": "ADD OUTPUT EXAMPLE HERE"}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def postmonitoringstats(
    item: MonStats,
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to post the monitoring statistics for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiWriteDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Post monitoring statistics for a specific site.
    """
    checkSite(deps, sitename)
    host = deps["dbI"].get("snmpmon", limit=1, search=[["hostname", item.hostname]])
    updatestate = "UPDATED"
    if host:
        out = {
            "id": host[0]["id"],
            "hostname": item.hostname,
            "updatedate": getUTCnow(),
            "output": jsondumps(item.output),
        }
        deps["dbI"].update("snmpmon", [out])
    else:
        out = {
            "hostname": item.hostname,
            "insertdate": getUTCnow(),
            "updatedate": getUTCnow(),
            "output": jsondumps(item.output),
        }
        updatestate = "INSERTED"
        deps["dbI"].insert("snmpmon", [out])
    return APIResponse.genResponse(request, {"Status": updatestate})


# =========================================================
# /{sitename}/monitoring/bgpstats
# =========================================================
@router.get(
    "/{sitename}/monitoring/bgpstats",
    summary="Get BGP Monitoring Statistics for Site",
    description=("Retrieves the latest BGP summary recorded by the periodic BGPMonitoring service."),
    tags=["Monitoring Metrics"],
    responses={
        **{
            200: {
                "description": "TODO",
                "content": {"application/json": {"TODO": "ADD OUTPUT EXAMPLE HERE"}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def getbgpmonitoringstats(
    request: Request,
    limit: int = Query(
        LIMIT_DEFAULT,
        description=f"The maximum number of results to return. Defaults to {LIMIT_DEFAULT}.",
        ge=LIMIT_MIN,
        le=LIMIT_MAX,
    ),
    sitename: str = Path(
        ...,
        description="The site name to retrieve the BGP monitoring statistics for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("limit")),
):
    """
    Get BGP monitoring statistics for a specific site.
    """
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, deps["dbI"].get("bgpmon", orderby=["updatedate", "DESC"], limit=limit))


@router.post(
    "/{sitename}/monitoring/bgpstats/rescan",
    summary="Force an immediate BGP stats rescan",
    description=("Signals BGPMonitoring to bypass its check interval and rescan BGP peers on its next cycle."),
    tags=["Monitoring Metrics"],
    responses={
        **{200: {"description": "Rescan requested.", "content": {"application/json": {"example": {"Status": "Rescan requested"}}}}},
        **DEFAULT_RESPONSES,
    },
)
async def forcebgprescan(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name to request a BGP rescan for.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiWriteDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Record a request to force an immediate BGP stats rescan."""
    checkSite(deps, sitename)
    deps["dbI"].insert("bgpforcerescan", [{"insertdate": getUTCnow()}])
    return APIResponse.genResponse(request, {"Status": "Rescan requested"})
