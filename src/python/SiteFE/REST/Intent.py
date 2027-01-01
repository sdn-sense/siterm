#!/usr/bin/env python3
# pylint: disable=line-too-long, too-many-arguments, too-many-positional-arguments, too-many-locals, too-many-return-statements, broad-exception-caught
"""
Path builder (intents) API Calls
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2026 ESnet
@License                : Apache License, Version 2.0
Date                    : 2026/12/15
"""

import asyncio
import hashlib
import json
import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from SiteFE.Intents.delta import buildDelta, buildHostQoSDelta
from SiteFE.Intents.hostqos import pinnedHostQoS, resolveHostQoS
from SiteFE.Intents.models import NAME_RE, PORT_RE, HostQoSClass, HostQoSIntent, IntentError, intentSchema, parseIntent, validationProblem
from SiteFE.Intents.models import Intent as IntentRequest
from SiteFE.Intents.network import MAX_VLAN, NO_END, SiteState, networkExport, withoutConnection
from SiteFE.Intents.resolver import _rfc3339, pinnedIntent, resolveIntent
from SiteFE.REST.Delta import (
    DeltaItem,
    _extract_sense_headers,
    _getdeltas,
    _parseIdempotencyKey,
    _record_delta_action,
    _submitToPolicyService,
)
from SiteFE.REST.dependencies import (
    DEFAULT_RESPONSES,
    APIResponse,
    StrictBool,
    apiReadDeps,
    checkPermissions,
    checkReadyState,
    checkSite,
    depGetModel,
    forbidExtraQueryParams,
)
from SiteFE.REST.Topo import ARCHIFY_HEADERS, loadActiveDeltas, loadTopology
from SiteRMLibs.ArchifyTopology import (
    ArchifyRenderError,
    ArchifyUnavailable,
    buildDiagram,
    portKey,
    renderDiagramHTML,
    summarizeServiceStates,
)
from SiteRMLibs.CustomExceptions import ModelNotFound, WrongInputError
from SiteRMLibs.DBModels import REGISTRY
from SiteRMLibs.DefaultParams import IDEMPOTENCY_STALE_TIMEOUT
from SiteRMLibs.MainUtilities import (
    evaldict,
    getAllHosts,
    getFileContentAsJson,
    getstartupconfig,
    getUTCnow,
)
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

router = APIRouter()

startupConfig = getstartupconfig()
log = logging.getLogger("SiteFE.REST.Intent")

MAX_BODY = 65536
PROBLEM_TYPE = "application/problem+json"
INTENT_STATES = Literal["submitting", "failed", "committed", "scheduled", "activating", "activated", "expired", "deleting", "deleted"]
LIVE_STATES = ("committed", "scheduled", "activating", "activated")
REPLAYED = {"Idempotent-Replayed": "true"}
# One Switch backend per site: each opens its own DB handle.
_SWITCHES = {}


class SchedulePatch(BaseModel):
    """Merge patch of the schedule; an absent member is unchanged, end null means no end."""

    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


class IntentPatch(BaseModel):
    """PATCH body: a schedule merge patch, new host QoS classes, or both."""

    model_config = ConfigDict(extra="forbid")
    schedule: SchedulePatch | None = None
    classes: list[HostQoSClass] | None = Field(default=None, min_length=1, max_length=16)

    @model_validator(mode="after")
    def _checkMembers(self):
        """At least one member is given and none is null."""
        if not self.model_fields_set:
            raise ValueError("give schedule or classes")
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class PreviewHop(BaseModel):
    """One path port of a preview request."""

    model_config = ConfigDict(extra="forbid")
    node: str = Field(pattern=NAME_RE)
    port: str = Field(pattern=PORT_RE, max_length=128)


class PreviewRequest(BaseModel):
    """Archify preview request."""

    model_config = ConfigDict(extra="forbid")
    path: list[PreviewHop] = Field(min_length=1, max_length=128)
    vlan_tag: int = Field(ge=1, le=MAX_VLAN)
    view: Literal["full", "graph"] = "full"


def _bodyDoc(contentType: str, description: str) -> dict:
    """Return the openapi_extra requestBody entry for a handler that reads the raw body."""
    return {"requestBody": {"required": True, "content": {contentType: {"schema": {"type": "object", "description": description}}}}}


def _problem(err: IntentError, headers: dict | None = None) -> JSONResponse:
    """Return an RFC 9457 problem response."""
    return JSONResponse(status_code=err.status, content=err.problem(), media_type=PROBLEM_TYPE, headers=headers)


def _storedProblem(status: int, body: dict) -> JSONResponse:
    """Return a stored problem document."""
    return JSONResponse(status_code=status, content=body, media_type=PROBLEM_TYPE, headers=REPLAYED)


def _json(request: Request, data: Any, status: int = 200, headers: dict | None = None) -> Response:
    """Return a JSON success response."""
    return APIResponse.genResponse(request, data, headers=headers, status_code=status)


def _etag(row: dict) -> str:
    """Return the strong ETag of an intent row."""
    return f'"{row["uid"]}-{row["version"]}"'


def _stripInternal(value: Any) -> Any:
    """Return value without any dict key starting with an underscore, recursively."""
    if isinstance(value, dict):
        return {key: _stripInternal(val) for key, val in value.items() if not str(key).startswith("_")}
    if isinstance(value, list):
        return [_stripInternal(val) for val in value]
    return value


def _errorText(err: Any) -> str:
    """Return a short text of a PolicyService error (dict from getError or plain text)."""
    if isinstance(err, dict):
        err = err.get("errMsg") or err.get("errType")
    return str(err)[:500] if err else "Delta rejected by PolicyService"


def _deltaError(delta: dict) -> str:
    """Return the error text stored on a deltas row."""
    try:
        return _errorText(evaldict(delta.get("error")))
    except WrongInputError:
        return _errorText(delta.get("error"))


def _schedule(start: int, end: int) -> dict:
    """Return the record schedule of an epoch window."""
    return {"start": _rfc3339(start), "end": None if end == NO_END else _rfc3339(end)}


def _record(row: dict, sitename: str) -> dict:
    """Return the IntentRecord of a row."""
    return {
        "id": row["uid"],
        "alias": row["alias"],
        "author": row["author"],
        "state": row["state"],
        "error": row["error"] or None,
        "schedule": _schedule(row["starttime"], row["endtime"]),
        "intent": json.loads(row["body"]),
        "resolved": _stripInternal(json.loads(row["resolved"])),
        "delta_id": row["deltaid"],
        "reduction_id": row["reductionid"],
        "connection_ids": json.loads(row["connids"]),
        "archify": f"/api/{sitename}/intents/{row['uid']}/archify",
        "history": _stripInternal(json.loads(row["history"])),
        "created": _rfc3339(row["insertdate"]),
        "updated": _rfc3339(row["updatedate"]),
    }


def _persist(dbI, uid: str, **fields) -> None:
    """Update an intent row by uid."""
    dbI.update("intents", [{"uid": uid, "updatedate": getUTCnow(), **fields}])


def _getRow(dbI, sitename: str, uid: str) -> dict | None:
    """Return the intent row of a site or None."""
    rows = dbI.get("intents", search=[["uid", uid], ["sitename", sitename]], limit=1)
    return rows[0] if rows else None


def _claim(dbI, row: dict) -> bool:
    """Mark a committed row submitting and bump its version, only if it is unchanged since it was read; the database decides, so this holds across FE workers."""
    table = REGISTRY["intents"].__table__
    where = (table.c.uid == row["uid"], table.c.version == row["version"], table.c.state == "committed")
    stmt = update(table).where(*where).values(state="submitting", version=row["version"] + 1, updatedate=getUTCnow())
    with dbI.db.engine.begin() as conn:
        return conn.execute(stmt).rowcount == 1


def _changeInProgress() -> IntentError:
    """Return the 409 for an intent that has a change or delete in flight."""
    return IntentError(409, "change-in-progress", "Change in progress", "Another change or delete of this intent is in progress. Read it again and retry.")


def _changePending(row: dict) -> bool:
    """Return True while the last class change of a derived row is not active yet; it may still fail and restore the old classes."""
    return row["state"] in ("committed", "activating") and any(entry.get("delta_id") == row["deltaid"] and "_previous" in entry for entry in json.loads(row["history"]))


def _notFound() -> IntentError:
    """Return the intent-not-found error."""
    return IntentError(404, "intent-not-found", "Intent not found", "No intent with this id exists for the site.")


def _deltaRow(dbI, deltaId: str | None) -> dict | None:
    """Return the deltas row or None."""
    if not deltaId:
        return None
    delta = _getdeltas(dbI, deltaID=deltaId)
    return delta if isinstance(delta, dict) else None


def _isHostQoS(row: dict) -> bool:
    """Return True when an intent row holds a host QoS request."""
    return json.loads(row["body"]).get("kind") == "hostqos"


def _internal(resolved: dict) -> dict:
    """Return the _internal part of a resolved path or host QoS document."""
    return resolved["_internal"] if resolved.get("kind") == "hostqos" else resolved["connections"][0]["_internal"]


def _buildAny(state: SiteState, resolved: dict, uid: str) -> tuple[str, list[str]]:
    """Return (N-Triples, connection ids) of a resolved path or host QoS document."""
    return buildHostQoSDelta(state, resolved, uid) if resolved.get("kind") == "hostqos" else buildDelta(state, resolved, uid)


def _resolveAny(state: SiteState, intent: IntentRequest | HostQoSIntent) -> dict:
    """Resolve a validated path or host QoS intent."""
    if isinstance(intent, HostQoSIntent):
        return resolveHostQoS(state, intent.toResolverDict(state.now))
    return resolveIntent(state, intent.toResolverDict(state.now))


def _undoChange(dbI, row: dict, text: str) -> dict | None:
    """Restore the row saved by the class change whose delta is row's deltaid and return it; None when the delta was not a class change."""
    history = json.loads(row["history"])
    for entry in reversed(history):
        if entry.get("delta_id") == row["deltaid"] and "_previous" in entry:
            # The failed delta never reached the model, so the classes before the change are still booked.
            entry["error"] = text
            fields = {**entry.pop("_previous"), "error": f"change failed: {text}", "history": json.dumps(history), "version": row["version"] + 1}
            _persist(dbI, row["uid"], **fields)
            return {**row, **fields}
    return None


def deriveState(dbI, row: dict, now: int, active: dict | None = None) -> dict:
    """Return the row with its state derived from the delta rows, the schedule and, when given, activeDeltas; stored transitions are written back."""
    state, error = row["state"], row["error"]
    if state == "submitting" and row["deltaid"] and now - row["updatedate"] > IDEMPOTENCY_STALE_TIMEOUT:
        # A change or delete whose worker died before it finished; the row still describes the booked delta.
        state = "committed"
        _persist(dbI, row["uid"], state=state)
    if state == "deleting":
        delta = _deltaRow(dbI, row["reductionid"])
        # A reduction row removed by DBCleaner was activated long ago.
        if delta is None or delta["state"] == "activated":
            state = "deleted"
            _persist(dbI, row["uid"], state=state)
        elif delta["state"] == "failed":
            state, error = "committed", f"delete failed: {_deltaError(delta)}"
            _persist(dbI, row["uid"], state=state, error=error)
    if state == "committed":
        delta = _deltaRow(dbI, row["deltaid"])
        if delta is not None and delta["state"] == "failed" and (restored := _undoChange(dbI, row, _deltaError(delta))):
            row, error = restored, restored["error"]
            delta = _deltaRow(dbI, row["deltaid"])
        if delta is None:
            state = "activated"
        elif delta["state"] == "failed":
            state, error = "failed", _deltaError(delta)
            _persist(dbI, row["uid"], state=state, error=error)
        elif delta["state"] == "activated":
            state = "scheduled" if row["starttime"] > now else "activated"
        elif delta["state"] == "activating":
            state = "activating"
    if state in LIVE_STATES and row["endtime"] <= now:
        state = "expired"
    # Not stored: an activeDeltas row that is missing or being rewritten must not fail an intent for good.
    key = "hostqos" if _isHostQoS(row) else "vsw"
    if state == "activated" and active and key in active and not any(connid in active[key] for connid in json.loads(row["connids"])):
        state, error = "failed", "connection is not in the active configuration"
    return {**row, "state": state, "error": error}


def loadSiteState(deps, sitename: str) -> SiteState:
    """Collect switch ports, host reports, topology and active deltas of a site into a SiteState."""
    config, dbI = deps["config"], deps["dbI"]
    try:
        if sitename not in _SWITCHES:
            # Delayed: the switch backends open their log files at import, which must not stop the API from starting.
            from SiteRMLibs.Backends.main import Switch  # pylint: disable=import-outside-toplevel

            _SWITCHES[sitename] = Switch(config, sitename)
        switchports = _SWITCHES[sitename].getinfo()["ports"]
    except Exception as ex:
        log.error("Switch info unavailable for %s: %s", sitename, ex)
        raise IntentError(503, "site-state-unavailable", "Site state unavailable", "Switch information is not available. Retry later.") from ex
    hosts = {}
    for name, host in getAllHosts(dbI).items():
        try:
            info = getFileContentAsJson(host["hostinfo"])
        except (OSError, ValueError, WrongInputError):
            continue
        if info:
            hosts[name] = {**host, "hostinfo": info}
    try:
        topology = loadTopology(deps, sitename)
    except HTTPException as ex:
        raise IntentError(503, "topology-unavailable", "Topology unavailable", "The site topology is not available. Retry later.") from ex
    return SiteState(sitename, config.getraw("MAIN"), switchports, hosts, topology, loadActiveDeltas(deps), getUTCnow())


async def _readJson(request: Request, contentType: str) -> Any:
    """Read and parse the request body; raise IntentError for size, media type and syntax problems."""
    length = request.headers.get("content-length", "")
    raw = b"" if length.isdigit() and int(length) > MAX_BODY else await request.body()
    if (length.isdigit() and int(length) > MAX_BODY) or len(raw) > MAX_BODY:
        raise IntentError(413, "body-too-large", "Body too large", f"The request body is limited to {MAX_BODY} bytes.")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != contentType:
        raise IntentError(415, "unsupported-media-type", "Unsupported media type", f"Content-Type must be {contentType}.")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as ex:
        raise IntentError(400, "invalid-json", "Invalid JSON", "The request body is not valid JSON.") from ex


def _notReady(deps) -> JSONResponse | None:
    """Return a 503 problem when the FE is not ready."""
    if checkReadyState(deps):
        return None
    return _problem(IntentError(503, "not-ready", "Not ready", "API is not in a ready state to accept requests. Retry later."))


async def _sendDelta(request: Request, deps, sitename: str, deltaId: str, **content: str) -> None:
    """Submit a delta (reduction and/or addition N-Triples) to PolicyService and commit it; raise IntentError on timeout or rejection."""
    dbI = deps["dbI"]
    try:
        modelId = depGetModel(dbI, limit=1, orderby=["insertdate", "DESC"])[0]["uid"]
    except ModelNotFound as ex:
        raise IntentError(503, "model-unavailable", "Model unavailable", "No model is available yet. Retry later.") from ex
    out = await _submitToPolicyService(request, deps, sitename, DeltaItem(id=deltaId, modelId=modelId, **content))
    if out is None:
        raise IntentError(504, "accept-timeout", "Accept timeout", "PolicyService did not answer in time")
    if out.get("State") != "accepted":
        text = _errorText(out.get("Error"))
        raise IntentError(409, "delta-rejected", "Delta rejected", text)
    delta = _getdeltas(dbI, deltaID=deltaId)
    if not isinstance(delta, dict):
        raise IntentError(500, "delta-missing", "Delta missing", "The accepted delta was not found.")
    deps["stateMachine"].stateChangerDelta(dbI, "committed", **delta)
    deps["stateMachine"].modelstatechanger(dbI, "add", **delta)
    _record_delta_action(dbI, deps["user"]["user_info"]["sub"], deltaId, "commit", _extract_sense_headers(request))


async def _claimAndSend(request: Request, deps, sitename: str, row: dict, deltaId: str, **content: str) -> None:
    """Claim the row, then send and commit the delta; the row goes back to committed at its old version when the send fails."""
    dbI = deps["dbI"]
    if not _claim(dbI, row):
        raise _changeInProgress()
    try:
        await _sendDelta(request, deps, sitename, deltaId, **content)
    except BaseException:
        _persist(dbI, row["uid"], state="committed", version=row["version"])
        raise


# =========================================================
# /api/{sitename}/topo/network
# =========================================================
@router.get(
    "/{sitename}/topo/network",
    summary="Get the site network (RFC 8345)",
    description="Returns switches, hosts, ports, VLANs, address pools, bandwidth and links of the site as an RFC 8345 network document. Supports If-None-Match.",
    tags=["Intents"],
    responses={200: {"description": "Network document"}, 304: {"description": "Not modified"}, **DEFAULT_RESPONSES},
)
async def getNetwork(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Get the site network export with an ETag."""
    checkSite(deps, sitename)
    try:
        state = loadSiteState(deps, sitename)
    except IntentError as ex:
        return _problem(ex)
    out = await asyncio.to_thread(networkExport, state)
    etag = '"' + hashlib.sha256(json.dumps(out, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest() + '"'
    sent = [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]
    if etag in sent or "*" in sent:
        return Response(status_code=304, headers={"ETag": etag})
    return _json(request, out, headers={"ETag": etag})


# =========================================================
# /api/{sitename}/intents/schema
# =========================================================
@router.get(
    "/{sitename}/intents/schema",
    summary="Get the intent JSON schema",
    description="Returns the JSON schema (draft 2020-12) of the intent request body.",
    tags=["Intents"],
    responses={200: {"description": "JSON schema"}, **DEFAULT_RESPONSES},
)
async def getIntentSchema(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Get the intent JSON schema."""
    checkSite(deps, sitename)
    return _json(request, intentSchema())


# =========================================================
# /api/{sitename}/intents (POST, GET)
# =========================================================
async def _resolveAndSubmit(request: Request, deps, sitename: str, intent: IntentRequest, uid: str) -> tuple[dict, str, list[str], str]:
    """Resolve the intent, submit and commit its addition delta; return (resolved, delta id, connection ids, ...)."""
    state = loadSiteState(deps, sitename)
    resolved = await asyncio.to_thread(_resolveAny, state, intent)
    ntriples, connids = _buildAny(state, resolved, uid)
    deltaId = str(uuid.uuid4())
    await _sendDelta(request, deps, sitename, deltaId, addition=ntriples)
    return resolved, deltaId, connids, ""


async def _submitIntent(request: Request, deps, sitename: str, intent: IntentRequest, obj: dict, idemKey: str | None) -> Response:
    """Run the submit steps 2 to 7 for a validated intent."""
    dbI, author = deps["dbI"], deps["user"]["user_info"]["sub"]
    fingerprint = hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    now = getUTCnow()
    if idemKey and (rows := dbI.get("intents", search=[["author", author], ["idemkey", idemKey]], limit=1)):
        old = rows[0]
        if old["fingerprint"] != fingerprint:
            return _problem(IntentError(422, "idempotency-key-reused", "Idempotency key reused", "Idempotency-Key was already used for a different intent request."))
        if old["respstatus"] is not None:
            body = json.loads(old["response"])
            if old["respstatus"] >= 400:
                return _storedProblem(old["respstatus"], body)
            return _json(request, body, old["respstatus"], {**REPLAYED, "Location": f"/api/{sitename}/intents/{old['uid']}", "ETag": _etag(old)})
        if now - old["insertdate"] < IDEMPOTENCY_STALE_TIMEOUT:
            return _inProgress()
        dbI.delete("intents", [["id", old["id"]]])
    uid = str(uuid.uuid4())
    row = {
        "uid": uid,
        "sitename": sitename,
        "alias": intent.alias,
        "author": author,
        "idemkey": idemKey,
        "fingerprint": fingerprint,
        "body": json.dumps(obj),
        "resolved": "{}",
        "connids": "[]",
        "state": "submitting",
        "error": "",
        "starttime": now,
        "endtime": NO_END,
        "version": 1,
        "history": "[]",
        "insertdate": now,
        "updatedate": now,
    }
    try:
        dbI.insert("intents", [row])
    except IntegrityError:
        return _inProgress()
    try:
        resolved, deltaId, connids, _ = await _resolveAndSubmit(request, deps, sitename, intent, uid)
    except IntentError as ex:
        if ex.status == 503:
            # Transient: leave no trace so a retry with the same key starts over.
            dbI.delete("intents", [["uid", uid]])
        else:
            _persist(dbI, uid, state="failed", error=ex.detail, respstatus=ex.status, response=json.dumps(ex.problem()))
        return _problem(ex)
    except Exception:
        log.exception("Intent %s failed unexpectedly", uid)
        err = IntentError(500, "internal-error", "Internal error", "The intent could not be processed. See the server log.")
        _persist(dbI, uid, state="failed", error=err.detail, respstatus=500, response=json.dumps(err.problem()))
        return _problem(err)
    internal = _internal(resolved)
    _persist(dbI, uid, state="committed", resolved=json.dumps(resolved), deltaid=deltaId, connids=json.dumps(connids), starttime=internal["start"], endtime=internal["end"])
    final = _getRow(dbI, sitename, uid)
    body = _record(final, sitename)
    _persist(dbI, uid, respstatus=202, response=json.dumps(body))
    return _json(request, body, 202, {"Location": f"/api/{sitename}/intents/{uid}", "ETag": _etag(final)})


def _inProgress() -> JSONResponse:
    """Return the 409 problem for an Idempotency-Key whose request is still being processed."""
    err = IntentError(409, "request-in-progress", "Request in progress", "A request with this Idempotency-Key is still being processed. Retry later with the same key.")
    return _problem(err, {"Retry-After": "10"})


@router.post(
    "/{sitename}/intents",
    summary="Submit or dry-run an intent",
    description=(
        "Resolves a path request and, unless `dry_run=true`, books it as a committed delta. A dry run needs read permission and has no side effects; "
        "a submit needs write permission and returns 202. A body with `kind: hostqos` books bandwidth classes for IP ranges on the hosts that carry them "
        "(see $defs.HostQoSIntent in GET /intents/schema) and needs admin permission, also for a dry run. "
        "Send `Idempotency-Key` to retry safely. Errors are RFC 9457 problem documents."
    ),
    tags=["Intents"],
    openapi_extra=_bodyDoc("application/json", "Intent request, see GET /intents/schema."),
    responses={
        200: {"description": "Dry-run document"},
        202: {"description": "Intent accepted and committed", "headers": {"Location": {"schema": {"type": "string"}}, "ETag": {"schema": {"type": "string"}}}},
        **{code: {"description": "Problem document", "content": {PROBLEM_TYPE: {}}} for code in (400, 409, 413, 415, 422, 504)},
        **DEFAULT_RESPONSES,
    },
)
async def submitIntent(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    dry_run: StrictBool = Query(False, description="Resolve only, without booking anything."),
    idempotencyKey: str | None = Header(None, alias="Idempotency-Key", description="Optional unique key to make retries safe."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("dry_run")),
):
    """Dry-run or submit a path builder intent."""
    checkSite(deps, sitename)
    if not dry_run:
        checkPermissions(deps["user"], ["write", "admin"])
    try:
        obj = await _readJson(request, "application/json")
        intent = parseIntent(obj)
    except IntentError as ex:
        return _problem(ex)
    except ValidationError as ex:
        return JSONResponse(status_code=422, content=validationProblem(ex), media_type=PROBLEM_TYPE)
    if isinstance(intent, HostQoSIntent):
        checkPermissions(deps["user"], ["admin"])
    if dry_run:
        try:
            state = loadSiteState(deps, sitename)
            resolved = await asyncio.to_thread(_resolveAny, state, intent)
        except IntentError as ex:
            return _problem(ex)
        return _json(request, _stripInternal(resolved))
    if (resp := _notReady(deps)) is not None:
        return resp
    return await _submitIntent(request, deps, sitename, intent, obj, _parseIdempotencyKey(idempotencyKey))


@router.get(
    "/{sitename}/intents",
    summary="List intents",
    description="Lists the intents of the site, newest first. The `state` filter applies to the derived state.",
    tags=["Intents"],
    responses={200: {"description": "Intent records"}, **DEFAULT_RESPONSES},
)
async def listIntents(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    limit: int = Query(100, ge=1, le=500, description="Maximum number of intents to return."),
    offset: int = Query(0, ge=0, description="Number of intents to skip."),
    state: INTENT_STATES | None = Query(None, description="Only intents in this derived state."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("limit", "offset", "state")),
):
    """List intents of a site."""
    checkSite(deps, sitename)
    dbI, now = deps["dbI"], getUTCnow()
    search = [["sitename", sitename]]
    active = loadActiveDeltas(deps)
    if state is None:
        rows = dbI.get("intents", search=search, orderby=["id", "DESC"], limit=limit, offset=offset)
        rows = [deriveState(dbI, row, now, active) for row in rows]
    else:
        # The state is derived, so the filter has to see every row before the page is cut.
        rows = [deriveState(dbI, row, now, active) for row in dbI.get("intents", search=search, orderby=["id", "DESC"])]
        rows = [row for row in rows if row["state"] == state][offset : offset + limit]
    return _json(request, {"intents": [_record(row, sitename) for row in rows], "limit": limit, "offset": offset})


# =========================================================
# Archify diagrams
# =========================================================
async def _renderPath(deps, sitename: str, pathId: str, ports: list[tuple[str, str]], vlan: int, view: str) -> Response:
    """Render the Archify diagram of one booked or previewed path."""
    hops = {}
    for node, port in ports:
        hops.setdefault(node, {})[portKey(port)] = {"port": port, "vlan": vlan, "state": ""}
    pathFilter = {"id": pathId, "state": "", "aliases": [], "hops": hops}
    try:
        health = summarizeServiceStates(deps["dbI"].get("servicestates"), getUTCnow())
        diagram = buildDiagram(loadTopology(deps, sitename), sitename, {"path": pathFilter}, health, cards=view == "full")
    except HTTPException:
        return _problem(IntentError(503, "topology-unavailable", "Topology unavailable", "The site topology is not available. Retry later."))
    if not diagram["ir"]["components"]:
        return _problem(IntentError(404, "no-devices", "No devices", "No topology devices match the path."))
    try:
        html = await asyncio.to_thread(renderDiagramHTML, diagram)
    except ArchifyUnavailable as ex:
        log.error("Archify renderer unavailable: %s", ex)
        return _problem(IntentError(503, "archify-unavailable", "Archify unavailable", "The Archify renderer is not available."))
    except ArchifyRenderError as ex:
        log.error("Archify failed to render %s: %s", pathId, ex)
        return _problem(IntentError(500, "archify-failed", "Archify failed", "Archify failed to render the diagram."))
    return HTMLResponse(content=html, headers=ARCHIFY_HEADERS)


@router.post(
    "/{sitename}/topo/archify/preview",
    summary="Preview a path as an Archify diagram",
    description="Renders the given path ports and VLAN as an Archify HTML diagram, without booking anything.",
    tags=["Intents"],
    response_class=HTMLResponse,
    openapi_extra=_bodyDoc("application/json", 'Body {"path": [{"node", "port"}], "vlan_tag": 1-4094, "view": "full"|"graph"}.'),
    responses={200: {"description": "Archify HTML diagram", "content": {"text/html": {}}}, **DEFAULT_RESPONSES},
)
async def previewArchify(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Render an Archify diagram of a candidate path."""
    checkSite(deps, sitename)
    try:
        req = PreviewRequest.model_validate(await _readJson(request, "application/json"))
    except IntentError as ex:
        return _problem(ex)
    except ValidationError as ex:
        return JSONResponse(status_code=422, content=validationProblem(ex), media_type=PROBLEM_TYPE)
    return await _renderPath(deps, sitename, "preview", [(hop.node, hop.port) for hop in req.path], req.vlan_tag, req.view)


@router.get(
    "/{sitename}/intents/{intent_id}/archify",
    summary="Get the Archify diagram of an intent",
    description="Renders the stored resolved path of the intent as an Archify HTML diagram.",
    tags=["Intents"],
    response_class=HTMLResponse,
    responses={200: {"description": "Archify HTML diagram", "content": {"text/html": {}}}, **DEFAULT_RESPONSES},
)
async def getIntentArchify(
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    intent_id: str = Path(..., max_length=255, description="The intent id."),
    view: Literal["full", "graph"] = Query("full", description="full: diagram with cards; graph: the diagram only."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("view")),
):
    """Render the diagram of a stored intent path."""
    checkSite(deps, sitename)
    row = _getRow(deps["dbI"], sitename, intent_id)
    if row is None:
        return _problem(_notFound())
    conns = json.loads(row["resolved"]).get("connections") or []
    if not conns:
        return _problem(IntentError(404, "path-unavailable", "Path unavailable", "The intent has no resolved path."))
    return await _renderPath(deps, sitename, row["uid"], [(hop["node"], hop["port"]) for hop in conns[0]["path"]], conns[0]["vlan_tag"], view)


# =========================================================
# /api/{sitename}/intents/{intent_id}
# =========================================================
@router.get(
    "/{sitename}/intents/{intent_id}",
    summary="Get an intent",
    description="Returns the intent record with its derived state and an ETag.",
    tags=["Intents"],
    responses={200: {"description": "Intent record"}, 404: {"description": "Problem document", "content": {PROBLEM_TYPE: {}}}, **DEFAULT_RESPONSES},
)
async def getIntent(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    intent_id: str = Path(..., max_length=255, description="The intent id."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Get one intent."""
    checkSite(deps, sitename)
    row = _getRow(deps["dbI"], sitename, intent_id)
    if row is None:
        return _problem(_notFound())
    row = deriveState(deps["dbI"], row, getUTCnow(), loadActiveDeltas(deps))
    return _json(request, _record(row, sitename), headers={"ETag": _etag(row)})


@router.delete(
    "/{sitename}/intents/{intent_id}",
    summary="Delete an intent",
    description="Submits and commits the reduction delta of a booked intent. Needs write permission.",
    tags=["Intents"],
    responses={
        202: {"description": "Intent record in state deleting"},
        **{code: {"description": "Problem document", "content": {PROBLEM_TYPE: {}}} for code in (404, 409, 504)},
        **DEFAULT_RESPONSES,
    },
)
async def deleteIntent(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    intent_id: str = Path(..., max_length=255, description="The intent id."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams()),
):
    """Delete a booked intent."""
    checkSite(deps, sitename)
    checkPermissions(deps["user"], ["write", "admin"])
    dbI = deps["dbI"]
    if (resp := _notReady(deps)) is not None:
        return resp
    row = _getRow(dbI, sitename, intent_id)
    if row is None:
        return _problem(_notFound())
    if _isHostQoS(row):
        checkPermissions(deps["user"], ["admin"])
    row = deriveState(dbI, row, getUTCnow())
    if row["state"] in ("deleting", "deleted"):
        return _problem(IntentError(409, "already-deleted", "Already deleted", "The intent is already deleted."))
    if row["state"] == "expired":
        return _problem(IntentError(409, "intent-expired", "Intent expired", "The intent has expired."))
    if row["state"] == "submitting":
        # A row that already has a delta is claimed by a change or delete; one without is still being submitted.
        return _problem(_changeInProgress() if row["deltaid"] else IntentError(409, "intent-not-modifiable", "Intent not modifiable", "The intent is still being submitted."))
    if _changePending(row):
        return _problem(_changeInProgress())
    changes = {"state": "deleted"}
    if row["state"] != "failed":
        try:
            resolved = json.loads(row["resolved"])
            _internal(resolved).update({"start": row["starttime"], "end": row["endtime"]})
            ntriples, _ = _buildAny(loadSiteState(deps, sitename), resolved, row["uid"])
            reductionId = str(uuid.uuid4())
            await _claimAndSend(request, deps, sitename, row, reductionId, reduction=ntriples)
        except IntentError as ex:
            return _problem(ex)
        except Exception:
            log.exception("Intent %s delete failed unexpectedly", row["uid"])
            return _problem(IntentError(500, "internal-error", "Internal error", "The intent could not be deleted. See the server log."))
        changes = {"state": "deleting", "reductionid": reductionId}
    _persist(dbI, row["uid"], version=row["version"] + 1, **changes)
    final = _getRow(dbI, sitename, row["uid"])
    return _json(request, _record(final, sitename), 202, {"ETag": _etag(final)})


def _repoint(ex: IntentError, pointer: str) -> IntentError:
    """Return ex with every error pointer replaced by the schedule pointer."""
    return IntentError(ex.status, ex.slug, ex.title, ex.detail, [{**err, "pointer": pointer} for err in ex.errors], ex.extra)


def _scheduleError(pointer: str, detail: str) -> IntentError:
    """Return a 422 problem for the schedule."""
    return IntentError(422, "invalid-schedule", "Invalid schedule", detail, [{"pointer": pointer, "detail": detail}])


def _newWindow(row: dict, patch: SchedulePatch, now: int) -> tuple[int, int, str]:
    """Return (start, end, pointer of the changed member) of a patched schedule or raise a 422 IntentError."""
    given = patch.model_fields_set
    if not given:
        raise _scheduleError("/schedule", "give start or end")
    if "start" in given and patch.start is None:
        raise _scheduleError("/schedule/start", "start cannot be null")
    if "start" in given and row["starttime"] <= now:
        raise _scheduleError("/schedule/start", "start cannot change once the intent has started")
    start = int(patch.start.timestamp()) if "start" in given else row["starttime"]
    end = row["endtime"]
    if "end" in given:
        end = int(patch.end.timestamp()) if patch.end else NO_END
    if end <= now or end <= start:
        raise _scheduleError("/schedule/end", "end must be in the future and after start")
    return start, end, "/schedule/end" if end != row["endtime"] else "/schedule/start"


def _changeSchedule(request: Request, deps, sitename: str, row: dict, patch: SchedulePatch, now: int) -> Response:
    """Change the start or end of a booked intent (derived row) through instancestartend; re-check bandwidth when the window grows."""
    dbI = deps["dbI"]
    if _changePending(row):
        return _problem(_changeInProgress())
    try:
        start, end, pointer = _newWindow(row, patch, now)
        resolved = json.loads(row["resolved"])
        if not (start >= row["starttime"] and end <= row["endtime"]):
            site = withoutConnection(loadSiteState(deps, sitename), row["uid"])
            try:
                if resolved.get("kind") == "hostqos":
                    resolveHostQoS(site, pinnedHostQoS(resolved, start, end))
                else:
                    resolveIntent(site, pinnedIntent(resolved, start, end))
            except IntentError as ex:
                raise _repoint(ex, pointer) from ex
    except IntentError as ex:
        return _problem(ex)
    dbI.insert("instancestartend", [{"instanceid": connid, "starttimestamp": start, "endtimestamp": end, "insertdate": now} for connid in json.loads(row["connids"])])
    _internal(resolved).update({"start": start, "end": end})
    resolved["schedule"] = _schedule(start, end)
    history = json.loads(row["history"]) + [{"author": deps["user"]["user_info"]["sub"], "time": _rfc3339(now), "old": _schedule(row["starttime"], row["endtime"]), "new": _schedule(start, end)}]
    _persist(dbI, row["uid"], starttime=start, endtime=end, resolved=json.dumps(resolved), version=row["version"] + 1, history=json.dumps(history))
    final = _getRow(dbI, sitename, row["uid"])
    return _json(request, _record(deriveState(dbI, final, now), sitename), headers={"ETag": _etag(final)})


async def _changeClasses(request: Request, deps, sitename: str, row: dict, patch: IntentPatch, now: int, dryRun: bool) -> Response:
    """Re-resolve a host QoS intent with new classes and send one delta that replaces its class triples, so the Agent changes rates without removing the classes."""
    dbI, body = deps["dbI"], json.loads(row["body"])
    try:
        # HostQoSIntent adds the checks across classes: unique names, no overlapping prefixes.
        newIntent = HostQoSIntent.model_validate({"kind": "hostqos", "host": body.get("host"), "classes": [cls.model_dump(exclude_none=True) for cls in patch.classes]})
    except ValidationError as ex:
        return JSONResponse(status_code=422, content=validationProblem(ex), media_type=PROBLEM_TYPE)
    try:
        start, end, _ = _newWindow(row, patch.schedule, now) if patch.schedule is not None else (row["starttime"], row["endtime"], "")
        state = loadSiteState(deps, sitename)
        old = json.loads(row["resolved"])
        _internal(old).update({"start": row["starttime"], "end": row["endtime"]})
        intent = {**pinnedHostQoS(old, start, end), "classes": newIntent.toResolverDict(now)["classes"]}
        resolved = await asyncio.to_thread(resolveHostQoS, withoutConnection(state, row["uid"]), intent)
        if dryRun:
            return _json(request, _stripInternal(resolved))
        reduction, _ = buildHostQoSDelta(state, old, row["uid"])
        addition, connids = buildHostQoSDelta(state, resolved, row["uid"])
        deltaId = str(uuid.uuid4())
        await _claimAndSend(request, deps, sitename, row, deltaId, reduction=reduction, addition=addition)
    except IntentError as ex:
        return _problem(ex)
    except Exception:
        log.exception("Intent %s class change failed unexpectedly", row["uid"])
        return _problem(IntentError(500, "internal-error", "Internal error", "The classes could not be changed. See the server log."))
    classes = [cls.model_dump(exclude_none=True) for cls in newIntent.classes]
    change = {"author": deps["user"]["user_info"]["sub"], "time": _rfc3339(now), "old": {"classes": body["classes"]}, "new": {"classes": classes}, "delta_id": deltaId}
    if (start, end) != (row["starttime"], row["endtime"]):
        change["old"]["schedule"], change["new"]["schedule"] = _schedule(row["starttime"], row["endtime"]), _schedule(start, end)
    change["_previous"] = {key: row[key] for key in ("body", "resolved", "deltaid", "connids", "starttime", "endtime")}
    history = json.loads(row["history"]) + [change]
    fields = {"body": json.dumps({**body, "classes": classes}), "resolved": json.dumps(resolved), "deltaid": deltaId, "connids": json.dumps(connids)}
    _persist(dbI, row["uid"], **fields, starttime=start, endtime=end, state="committed", error="", version=row["version"] + 1, history=json.dumps(history))
    final = _getRow(dbI, sitename, row["uid"])
    return _json(request, _record(deriveState(dbI, final, now), sitename), headers={"ETag": _etag(final)})


@router.patch(
    "/{sitename}/intents/{intent_id}",
    summary="Change the schedule or host QoS classes of an intent",
    description=(
        "Merge patch of `schedule.start` and `schedule.end` (null end means no end) and, for a host QoS intent, `classes` (the full new class list). "
        "New classes are sent as one delta that replaces the old class triples, so the Agents change rates in place; this needs the intent "
        "in state scheduled or activated. `dry_run=true` returns the new placement without changing anything. Needs admin permission and `If-Match`."
    ),
    tags=["Intents"],
    openapi_extra=_bodyDoc("application/merge-patch+json", 'Body {"schedule"?: {"start"?: RFC3339, "end"?: RFC3339|null}, "classes"?: [HostQoSClass]}.'),
    responses={
        200: {"description": "Updated intent record, or the dry-run document"},
        **{code: {"description": "Problem document", "content": {PROBLEM_TYPE: {}}} for code in (404, 409, 412, 413, 415, 422, 428, 504)},
        **DEFAULT_RESPONSES,
    },
)
async def patchIntent(
    request: Request,
    sitename: str = Path(..., description="The site name.", examples=[startupConfig.get("SITENAME", "default")]),
    intent_id: str = Path(..., max_length=255, description="The intent id."),
    dry_run: StrictBool = Query(False, description="Resolve new classes only, without booking anything."),
    ifMatch: str | None = Header(None, alias="If-Match", description="ETag of the intent record."),
    deps=Depends(apiReadDeps),
    _forbid=Depends(forbidExtraQueryParams("dry_run")),
):
    """Change the start, end or host QoS classes of a booked intent."""
    checkSite(deps, sitename)
    checkPermissions(deps["user"], ["admin"])
    dbI = deps["dbI"]
    row = _getRow(dbI, sitename, intent_id)
    if row is None:
        return _problem(_notFound())
    if ifMatch is None:
        return _problem(IntentError(428, "precondition-required", "Precondition required", "Send If-Match with the ETag of the intent."))
    if ifMatch.strip() != _etag(row):
        return _problem(IntentError(412, "etag-mismatch", "ETag mismatch", "The intent changed since it was read. Read it again."))
    try:
        patchDoc = IntentPatch.model_validate(await _readJson(request, "application/merge-patch+json"))
    except IntentError as ex:
        return _problem(ex)
    except ValidationError as ex:
        return JSONResponse(status_code=422, content=validationProblem(ex), media_type=PROBLEM_TYPE)
    if patchDoc.classes is not None and not _isHostQoS(row):
        return _problem(IntentError(422, "invalid-patch", "Invalid patch", "Only host QoS intents have classes.", [{"pointer": "/classes", "detail": "not a host QoS intent"}]))
    if dry_run and patchDoc.classes is None:
        return _problem(IntentError(422, "invalid-patch", "Invalid patch", "A dry run needs classes.", [{"pointer": "/classes", "detail": "give classes for a dry run"}]))
    if not dry_run and (resp := _notReady(deps)) is not None:
        return resp
    now = getUTCnow()
    derived = deriveState(dbI, row, now)
    if derived["version"] != row["version"]:
        return _problem(IntentError(412, "etag-mismatch", "ETag mismatch", "The intent changed since it was read. Read it again."))
    if derived["state"] not in LIVE_STATES:
        return _problem(IntentError(409, "intent-not-modifiable", "Intent not modifiable", f"An intent in state {derived['state']} cannot be changed."))
    if patchDoc.classes is not None:
        if derived["state"] not in ("scheduled", "activated"):
            return _problem(IntentError(409, "change-in-progress", "Change in progress", f"The intent is {derived['state']}. Change its classes once it is scheduled or activated."))
        return await _changeClasses(request, deps, sitename, derived, patchDoc, now, dry_run)
    return _changeSchedule(request, deps, sitename, derived, patchDoc.schedule, now)
