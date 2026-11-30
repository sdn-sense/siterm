#!/usr/bin/env python3
"""
SENSE-O login (Keycloak device flow), encrypted token storage in the SiteRM DB and a REST client using it.

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2026/11/24
"""

import base64
import json
import os
import time
from urllib.parse import urlparse

import httpx
import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from SiteRMLibs.CustomExceptions import IssuesWithAuth
from SiteRMLibs.DBBackend import getUTCnow, loadEnvFile

DEFAULT_API_URL = "https://sense-o.es.net:8443/StackV-web/restapi"
DEFAULT_CLIENT_ID = "sense-cli"
SCOPE = "openid offline_access"
HTTP_TIMEOUT = 30
KDF_ITERATIONS = 600000


def issuerFor(apiurl):
    """Return the usual SENSE-O Keycloak issuer for an API URL: same host, port 8543, realm StackV."""
    return f"https://{urlparse(apiurl).hostname}:8543/realms/StackV"


def checkHttps(url):
    """Return url without a trailing slash; raises ValueError unless it is an https URL."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{url} is not an https:// URL.")
    return url.rstrip("/")


def _fernet(salt):
    """Return a Fernet cipher keyed by MARIA_DB_PASSWORD and salt."""
    loadEnvFile()
    password = os.environ.get("MARIA_DB_PASSWORD")
    if not password:
        raise ValueError("MARIA_DB_PASSWORD is not set; cannot encrypt or decrypt SENSE-O tokens.")
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITERATIONS)
    return Fernet(base64.urlsafe_b64encode(kdf.derive(password.encode())))


def encryptSecret(data):
    """Encrypt a dict with a key derived from the DB password; returns 'salt:token'."""
    salt = os.urandom(16)
    return f"{base64.urlsafe_b64encode(salt).decode()}:{_fernet(salt).encrypt(json.dumps(data).encode()).decode()}"


def decryptSecret(value):
    """Decrypt a value made by encryptSecret; raises InvalidToken if the DB password changed."""
    salt, token = value.split(":", 1)
    return json.loads(_fernet(base64.urlsafe_b64decode(salt)).decrypt(token.encode()))


def _endpoint(issuer, name):
    """Return a Keycloak OpenID Connect endpoint URL."""
    return f"{issuer}/protocol/openid-connect/{name}"


def _oauthError(resp):
    """Return the OAuth error code of a response, or '' if it has none."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    return str(body.get("error", "")) if isinstance(body, dict) else ""


def _username(token):
    """Return preferred_username from an access token, unverified and for display only."""
    try:
        return str(jwt.decode(token, options={"verify_signature": False}).get("preferred_username", ""))
    except jwt.PyJWTError:
        return ""


def deviceLogin(http, issuer, clientid):
    """Print the URL and code to approve in a browser, poll until approved and return the token response."""
    resp = http.post(_endpoint(issuer, "auth/device"), data={"client_id": clientid, "scope": SCOPE})
    if resp.status_code != 200:
        raise IssuesWithAuth(f"Device login request failed: HTTP {resp.status_code} {_oauthError(resp)}".strip())
    device = resp.json()
    interval = int(device.get("interval", 5))
    expires = int(device.get("expires_in", 600))
    print(f"Open {device.get('verification_uri_complete') or device.get('verification_uri')} in a browser and approve code {device.get('user_code')}")
    print(f"Waiting up to {expires // 60} minutes for the approval...")
    deadline = time.time() + expires
    while time.time() < deadline:
        time.sleep(interval)
        try:
            resp = http.post(
                _endpoint(issuer, "token"),
                data={"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": device["device_code"], "client_id": clientid},
            )
        except httpx.HTTPError:
            continue
        if resp.status_code == 200:
            return resp.json()
        error = _oauthError(resp)
        if error == "slow_down":
            interval += 5
        elif error not in ("authorization_pending", ""):
            raise IssuesWithAuth(f"Device login failed: {error}")
    raise IssuesWithAuth("Device login expired before it was approved.")


def login(dbI, http, apiurl, issuer, clientid):
    """Log in to one orchestrator and store its tokens, replacing an older login; returns the orchestrator name."""
    apiurl, issuer = checkHttps(apiurl), checkHttps(issuer)
    tokens = deviceLogin(http, issuer, clientid)
    if not tokens.get("refresh_token"):
        raise IssuesWithAuth("SENSE-O returned no refresh token (offline_access not granted?). The monitor needs one.")
    now = getUTCnow()
    orchestrator = urlparse(apiurl).hostname
    secret = encryptSecret({"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]})
    dbI.delete("senseotokens", [["orchestrator", orchestrator]])
    dbI.insert(
        "senseotokens",
        [
            {
                "orchestrator": orchestrator,
                "apiurl": apiurl,
                "issuer": issuer,
                "clientid": clientid,
                "username": _username(tokens["access_token"]),
                "secret": secret,
                "accessexpires": now + int(tokens.get("expires_in", 0)),
                "lasterror": "",
                "insertdate": now,
                "updatedate": now,
            }
        ],
    )
    return orchestrator


def describeLogins(dbI):
    """Return one status line per stored SENSE-O login, without any secret."""
    now = getUTCnow()
    lines = []
    for row in dbI.get("senseotokens", orderby=["orchestrator", "asc"]):
        left = row["accessexpires"] - now
        token = f"access token valid for {left // 60} more min" if left > 0 else "access token expired, it is refreshed on next use"
        line = f"{row['orchestrator']}: user {row['username'] or 'unknown'}, {token}, updated {(now - row['updatedate']) // 60} min ago, api {row['apiurl']}, issuer {row['issuer']}"
        lines.append(f"{line}, last error: {row['lasterror']}" if row["lasterror"] else line)
    return lines


def _age(now, then):
    """Return how long ago a unix time was, e.g. '5 min ago'."""
    return f"{max(now - then, 0) // 60} min ago" if then else "never"


def _requestLines(request):
    """Return one line per connection and terminal of the request submitted to SENSE-O."""
    lines = []
    for conn in request.get("connections", []) if isinstance(request, dict) else []:
        bandwidth = conn.get("bandwidth", {})
        pool = conn.get("ip_address_pool", {})
        lines.append(f"   request: {request.get('type', '')} '{conn.get('name', '')}', {bandwidth.get('qos_class', '')} {bandwidth.get('capacity', '')}".rstrip() + (f", pool {pool.get('name')} {pool.get('netmask', '')}" if pool else ""))
        for term in conn.get("terminals", []):
            extra = " ".join(f"{key}={term[key]}" for key in ("assign_ip", "ipv6_prefix_list", "ipv4_prefix_list") if key in term)
            lines.append(f"      terminal {term.get('uri', '')} vlan {term.get('vlan_tag', '')} {extra}".rstrip())
    return lines


def _field(row, key):
    """Return a manifest value, or '-' when SENSE-O left the query placeholder (?name?) unresolved."""
    value = str(row.get(key, "") or "")
    return "-" if not value or (value.startswith("?") and value.endswith("?")) else value


def _portLines(manifest):
    """Return the ports, VLANs, MACs, addresses and hosts of an instance manifest."""
    lines = []
    for port in manifest.get("Ports", []) if isinstance(manifest, dict) else []:
        lines.append(f"   port {_field(port, 'Port')}")
        lines.append(f"      name {_field(port, 'Name')} node {_field(port, 'Node')} site {_field(port, 'Site')} vlan {_field(port, 'Vlan')} peer {_field(port, 'Peer')}")
        lines.append(f"      mac {_field(port, 'Mac')} ipv4 {_field(port, 'IPv4')} ipv6 {_field(port, 'IPv6')}")
        for host in port.get("Host", []):
            lines.append(f"      host {_field(host, 'Name')} {_field(host, 'Interface')} mac {_field(host, 'Mac')} ipv4 {_field(host, 'IPv4')} ipv6 {_field(host, 'IPv6')}")
    return lines


def _driverLines(content):
    """Return the lines describing how the orchestrator sees this site's driver."""
    driver, now = content.get("driver", {}), getUTCnow()
    lines = [f"   {content['reason']}"] if content.get("reason") else []
    if driver:
        lines.append(f"   orchestrator driver {driver.get('id', '')} ({str(driver.get('driverEjbPath', '')).rsplit('/', 1)[-1]}): status {driver.get('status')}, health {driver.get('health')}, errors {driver.get('errors')}, locked {driver.get('locked')}")
        lines.append(f"   orchestrator model version {driver.get('version') or 'none'}, driver refreshed {driver.get('updateTime') or 'never'}")
    if content.get("modelTime"):
        lines.append(f"   newest SiteRM model {_age(now, content['modelTime'])}")
    return lines


def describeResults(rows, full=False):
    """Return the lines describing the stored SenseOMonitor results; full adds the ports, MACs and addresses of each manifest."""
    now = getUTCnow()
    lines = []
    # Per orchestrator: the driver first, then the isAlias check, then the instances.
    for row in sorted(rows, key=lambda row: (row["orchestrator"], {"driver": 0, "isalias": 1}.get(row["checktype"], 2))):
        content = row["content"] if isinstance(row["content"], dict) else {}
        lines.append("-" * 50)
        if row["checktype"] == "driver":
            lines.append(f"{row['orchestrator']} SiteRM driver {content.get('topology', '')}: {row['status']} {content.get('error', '')}".rstrip())
            lines += _driverLines(content)
            continue
        if row["checktype"] != "instance":
            lines.append(f"{row['orchestrator']} {row['checktype']} {row['checkkey']}: {row['status']} {content.get('error', '')}".rstrip())
            lines += [f"   {msg}" for msg, _code in content.get("warnings", [])]
            continue
        info = content.get("instance", {})
        config = info.get("configState")
        stable = "no configuration state" if not config else ("STABLE" if config == "STABLE" else f"NOT STABLE ({config})")
        lines.append(f"{row['orchestrator']} instance {row['checkkey']}: {row['status']}, {stable} {content.get('error', '')}".rstrip())
        for label, value in (
            ("alias", info.get("alias")),
            ("requestor", ", ".join(info.get("owners") or [info.get("owner", "")])),
            ("created", info.get("creation_time")),
            ("last change", info.get("timestamp")),
            ("last state", info.get("lastState")),
            ("provisioned", info.get("provisioned")),
            ("drifted", info.get("drifted")),
            ("locked", info.get("locked")),
            ("archived", info.get("archived")),
        ):
            if value not in (None, ""):
                lines.append(f"   {label}: {value}")
        lines += _requestLines(info.get("request", {}))
        lines.append(f"   checked {_age(now, row['updatedate'])}, manifest {_age(now, content.get('manifestdate'))}" + (f" (manifest error {content['manifesterror']})" if content.get("manifesterror") else ""))
        if full:
            lines += _portLines(content.get("manifest", {}))
    return lines


class SenseOClient:
    """SENSE-O REST client for one stored login; refreshes the access token and stores rotated tokens."""

    def __init__(self, dbI, row, http):
        self.dbI = dbI
        self.row = dict(row)
        self.http = http
        self.refreshed = False
        try:
            self.tokens = decryptSecret(row["secret"])
        except InvalidToken as ex:
            raise self._authError("the stored tokens cannot be decrypted (MARIA_DB_PASSWORD changed?). Log in again with siterm-sense-login.") from ex
        except ValueError as ex:
            raise self._authError(f"the stored tokens are unreadable: {ex}") from ex

    def _update(self, **values):
        """Update this login's row, unless it was removed or replaced by a new login meanwhile."""
        if self.dbI.get("senseotokens", search=[["id", self.row["id"]]]):
            self.dbI.update("senseotokens", [{"id": self.row["id"], "updatedate": getUTCnow(), **values}])

    def _authError(self, msg):
        """Store msg as the login's last error and return the IssuesWithAuth to raise."""
        self._update(lasterror=msg[:1024])
        return IssuesWithAuth(f"SENSE-O login for {self.row['orchestrator']}: {msg}")

    def refresh(self):
        """Get a new access token with the refresh token and store the new tokens."""
        data = {"grant_type": "refresh_token", "refresh_token": self.tokens["refresh_token"], "client_id": self.row["clientid"]}
        try:
            resp = self.http.post(_endpoint(self.row["issuer"], "token"), data=data)
        except httpx.HTTPError as ex:
            raise self._authError(f"token refresh failed: {ex}") from ex
        if resp.status_code != 200:
            error = _oauthError(resp) or f"HTTP {resp.status_code}"
            hint = " Log in again with siterm-sense-login." if error == "invalid_grant" else ""
            raise self._authError(f"token refresh failed: {error}.{hint}")
        tokens = resp.json()
        # Keycloak may rotate the refresh token; keep the old one when it does not.
        self.tokens = {"access_token": tokens["access_token"], "refresh_token": tokens.get("refresh_token") or self.tokens["refresh_token"]}
        self.row["accessexpires"] = getUTCnow() + int(tokens.get("expires_in", 0))
        self.refreshed = True
        self._update(secret=encryptSecret(self.tokens), accessexpires=self.row["accessexpires"], lasterror="")

    def _send(self, method, path, headers=None, **kwargs):
        """Send one request with the current access token."""
        headers = {"Accept": "application/json", **(headers or {}), "Authorization": f"Bearer {self.tokens['access_token']}"}
        return self.http.request(method, f"{self.row['apiurl']}{path}", headers=headers, **kwargs)

    def request(self, method, path, **kwargs):
        """Send an authenticated request to the SENSE-O REST API and return the response."""
        if self.row["accessexpires"] - getUTCnow() < 60:
            self.refresh()
        resp = self._send(method, path, **kwargs)
        # A 401 with a token refreshed in this session means no access, so do not refresh again.
        if resp.status_code == 401 and not self.refreshed:
            self.refresh()
            resp = self._send(method, path, **kwargs)
        return resp

    def revoke(self):
        """Revoke the stored refresh token at Keycloak."""
        data = {"client_id": self.row["clientid"], "token": self.tokens["refresh_token"], "token_type_hint": "refresh_token"}
        self.http.post(_endpoint(self.row["issuer"], "revoke"), data=data).raise_for_status()
