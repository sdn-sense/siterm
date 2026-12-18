#!/usr/bin/env python3
# ruff: noqa: B008, N999, PIE800, UP006, UP035, UP045
# pylint: disable=line-too-long, too-many-arguments, too-many-positional-arguments
"""
Topology API Calls
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2025 ESnet
@License                : Apache License, Version 2.0
Date                    : 2025/07/14
"""

import html
import json
import os
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import HTMLResponse
from SiteFE.REST.dependencies import (
    DEFAULT_RESPONSES,
    APIResponse,
    apiReadDeps,
    checkSite,
    forbidExtraQueryParams,
)
from SiteRMLibs.MainUtilities import (
    evaldict,
    getFileContentAsJson,
    getstartupconfig,
    getUTCnow,
)
from SiteRMLibs.TopologyGraph import (
    activePath,
    activePaths,
    buildGraph,
    summarizeServiceStates,
)

router = APIRouter()

startupConfig = getstartupconfig()
GRAPH_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


ARCHIFY_SUNSET = "Wed, 17 Feb 2027 00:00:00 GMT"


def graphPage(url, method="GET", body=None, graph=None):
    """Return an HTML page that feeds the sandboxed React viewer: with the given graph, else with JSON fetched using the user's credentials."""
    if method not in {"GET", "POST"}:
        raise ValueError("topology graph requests must be GET or POST")
    payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
    embedded = json.dumps(graph, separators=(",", ":")) if graph is not None else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Topology graph</title>
<style>html,body{{height:100%;margin:0}}iframe{{display:block;width:100%;height:100%;border:0}}</style></head>
<body data-url="{html.escape(url)}" data-method="{method}" data-body="{html.escape(payload)}" data-graph="{html.escape(embedded)}">
<p id="topology-status" role="status">Loading topology…</p>
<iframe id="topology-frame" title="Topology graph" src="/topology/embed.html" sandbox="allow-scripts allow-downloads"></iframe>
<script src="/assets/js/page/topoframe.js"></script>
</body></html>"""


def loadTopology(deps, sitename):
    """Load topology.json for the site or raise 404."""
    topodir = os.path.join(deps["config"].get(sitename, "privatedir"), "Topology")
    topofname = os.path.join(topodir, "topology.json")
    if not os.path.isfile(topofname):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Topology file not found for site '{sitename}'",
        )
    return getFileContentAsJson(topofname)


def loadActiveDeltas(deps):
    """Return the activeDeltas output (empty dict when there are none)."""
    rows = deps["dbI"].get("activeDeltas", orderby=["insertdate", "DESC"], limit=1)
    return evaldict(rows[0]["output"]) if rows else {}


# =========================================================
# /api/{sitename}/topo/gettopology
# =========================================================


@router.get(
    "/{sitename}/topo/gettopology",
    summary="Get Topology JSON",
    description=("Returns the topology in JSON format for the given site name. If the topology file is not found, a 404 error is returned."),
    tags=["Topology"],
    responses={
        **{
            200: {
                "description": "Topology JSON successfully returned",
                "content": {
                    "application/json": {
                        "example": {
                            "switchname1": {
                                "topo": {},
                                "DeviceInfo": {"type": "switch", "name": "switchname1"},
                                "_id": 0,
                            },
                            "wan2": {
                                "_id": 2,
                                "topo": {
                                    "PortChannel500": {
                                        "device": "switchname1",
                                        "port": {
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
                                    }
                                },
                                "DeviceInfo": {
                                    "type": "cloud",
                                    "name": "urn:ogf:network:sense-isAlias-sdn-sense.dev:2025:switchname2:PortChannel500",
                                },
                            },
                            "wan3": {
                                "_id": 3,
                                "topo": {
                                    "Port-Channel502": {
                                        "device": "switchname1",
                                        "port": {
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
                                    }
                                },
                                "DeviceInfo": {
                                    "type": "cloud",
                                    "name": "urn:ogf:network:sense-isAlias-sdn-sense.dev:2025:switchname2:Port-Channel502",
                                },
                            },
                        }
                    }
                },
            },
            404: {
                "description": "Topology file not found",
                "content": {"application/json": {"example": {"detail": "Topology file not found for site"}}},
            },
        },
        **DEFAULT_RESPONSES,
    },
)
async def gettopology(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name whose topology is requested.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    Get topology in JSON format for the given site.

    - **sitename**: The site name whose topology is requested.
    - Returns topology as JSON if found, else 404 if file is missing.
    """
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, loadTopology(deps, sitename))


# =========================================================
# /api/{sitename}/topo/graph
# =========================================================


@router.get(
    "/{sitename}/topo/graph",
    summary="Get Topology graph",
    description=(
        "Returns the site topology as the {name, subtitle, status, nodes, edges} graph the web UI's topology viewer draws. "
        "Optional repeated `switch` and `server` query parameters limit the graph to those devices; WAN peers follow their switches. "
        "`path` limits it to one active L2 connection."
    ),
    tags=["Topology"],
    responses={
        200: {"description": "Topology graph", "content": {"application/json": {"example": {"name": "Site topology", "subtitle": "", "status": "OK", "nodes": [], "edges": []}}}},
        404: {
            "description": "Topology file not found or no devices match the filters",
            "content": {"application/json": {"example": {"detail": "Topology file not found for site"}}},
        },
        **DEFAULT_RESPONSES,
    },
)
async def getgraph(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name whose topology is requested.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    switch: Optional[List[str]] = Query(None, description="Only include these switches (repeatable)."),
    server: Optional[List[str]] = Query(None, description="Only include these servers (repeatable)."),
    path: Optional[str] = Query(None, max_length=1024, description="Only show the devices and links of this active L2 connection id."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("switch", "server", "path")),
):
    """
    Get the topology graph for the web UI's topology viewer.

    - **sitename**: The site name whose topology is requested.
    - **switch** / **server**: Optional device filters.
    - **path**: Optional active L2 connection id.
    """
    return APIResponse.genResponse(request, siteGraph(deps, sitename, switch, server, path), headers={"Cache-Control": "no-store"})


def siteGraph(deps, sitename, switch, server, path):
    """Build the filtered topology graph of a site, or raise 404."""
    checkSite(deps, sitename)
    filters = {"switch": switch, "server": server}
    if path:
        filters["path"] = activePath(loadActiveDeltas(deps), path)
        if filters["path"] is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Active connection '{path}' not found for site '{sitename}'")
    health = summarizeServiceStates(deps["dbI"].get("servicestates"), getUTCnow())
    graph = buildGraph(loadTopology(deps, sitename), sitename, filters, health)
    if not graph["nodes"]:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No topology devices match the selected filters for site '{sitename}'",
        )
    return graph


# =========================================================
# /api/{sitename}/topo/archify (deprecated)
# =========================================================


@router.get(
    "/{sitename}/topo/archify",
    summary="Get Topology as an HTML page (deprecated)",
    description=(
        "Deprecated: use `topo/graph`. Kept until the Sunset date so clients written for the Archify renderer keep working; "
        "it returns the same filtered graph inside the React Flow viewer page. Accepts the old `view` parameter and ignores it."
    ),
    tags=["Topology"],
    deprecated=True,
    response_class=HTMLResponse,
    responses={
        200: {"description": "Topology viewer page", "content": {"text/html": {}}},
        404: {
            "description": "Topology file not found or no devices match the filters",
            "content": {"application/json": {"example": {"detail": "Topology file not found for site"}}},
        },
        **DEFAULT_RESPONSES,
    },
)
async def getarchify(
    sitename: str = Path(
        ...,
        description="The site name whose topology is requested.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    switch: Optional[List[str]] = Query(None, description="Only include these switches (repeatable)."),
    server: Optional[List[str]] = Query(None, description="Only include these servers (repeatable)."),
    path: Optional[str] = Query(None, max_length=1024, description="Only show the devices and links of this active L2 connection id."),
    _view: Literal["full", "graph"] = Query("full", alias="view", description="Ignored; accepted for old clients."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("switch", "server", "path", "view")),
):
    """
    Deprecated alias of topo/graph that returns the viewer page.
    - **sitename**: The site name whose topology is requested.
    - **switch** / **server** / **path**: As for topo/graph.
    """
    graph = siteGraph(deps, sitename, switch, server, path)  # validates sitename before it is used in a header
    headers = {**GRAPH_HEADERS, "Deprecation": "true", "Sunset": ARCHIFY_SUNSET, "Link": f'</api/{sitename}/topo/graph>; rel="successor-version"'}
    return HTMLResponse(content=graphPage("", graph=graph), headers=headers)


# =========================================================
# /api/{sitename}/topo/paths
# =========================================================


@router.get(
    "/{sitename}/topo/paths",
    summary="List active L2 paths",
    description="Lists active L2 connections (activeDeltas vsw) with their VLANs, state and devices, for the topology path filter.",
    tags=["Topology"],
    responses={
        200: {"description": "Active L2 connections", "content": {"application/json": {"example": [{"id": "urn:...:conn+abc", "state": "activated", "vlans": [3610], "devices": ["sw1", "dtn1"]}]}}},
        **DEFAULT_RESPONSES,
    },
)
async def getpaths(
    request: Request,
    sitename: str = Path(
        ...,
        description="The site name whose active paths are requested.",
        examples=[startupConfig.get("SITENAME", "default")],
    ),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """
    List active L2 connections for the topology path filter.
    """
    checkSite(deps, sitename)
    return APIResponse.genResponse(request, activePaths(loadActiveDeltas(deps)))
