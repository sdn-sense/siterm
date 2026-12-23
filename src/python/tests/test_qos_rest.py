# pylint: disable=missing-function-docstring,missing-module-docstring,too-many-instance-attributes,arguments-differ,protected-access
"""Tests for SiteFE.REST.QoS, run against a real sqlite DB through the real dbinterface and the real permission checks."""

import importlib
import json
import os
import tempfile
from unittest import mock

import pytest

# Everything below runs at import: point the app at a throwaway config and DB, and stub the heavy startup objects.
TMPDIR = tempfile.mkdtemp(prefix="qostest")
CONFIG_FILE = os.path.join(TMPDIR, "siterm.yaml")
with open(CONFIG_FILE, "w", encoding="utf-8") as _fd:
    _fd.write("SITENAME: testsite\n")
os.environ["SITERM_CONFIG_FILE"] = CONFIG_FILE
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(TMPDIR, 'qos.db')}"

# pylint: disable=wrong-import-position,import-error
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.dialects.mysql import LONGTEXT  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402


@compiles(LONGTEXT, "sqlite")
def _longtextAsText(_element, _compiler, **_kw):
    return "TEXT"


with (
    mock.patch("SiteRMLibs.GitConfig.getGitConfig"),
    mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
    mock.patch("SiteRMLibs.Auth.AuthHandler"),
    mock.patch("SiteFE.PolicyService.stateMachine.StateMachine"),
):
    deps = importlib.import_module("SiteFE.REST.dependencies")

from SiteFE.REST.QoS import (  # noqa: E402
    MAX_ERROR,
    hostDevices,
    router,
    setStatus,
    writePolicies,
)
from SiteRMLibs.DBBackend import dbinterface  # noqa: E402
from SiteRMLibs.DBModels import Base, Host, QoSPolicy, QoSStatus  # noqa: E402

SITE = "testsite"
READ, WRITE, ADMIN = 1, 2, 4
GOOD = "interface eth0 world-out output rate 100gbit\n  class atlas commit 32gbit max 100gbit\n    match6 dst 2001:db8:1::/64\n"
GOOD2 = "interface eth0 world-out output rate 100gbit\n  class cms commit 10gbit max 100gbit\n    match6 dst 2001:db8:2::/64\n"
# 99000 mbit available on eth0 (100G port, 1G reserved), 100G commit is too much
TOOMUCH = "interface eth0 world-out output rate 100gbit\n  class big commit 100gbit\n    match all\n"


@pytest.fixture(name="env")
def envFixture():
    """App with a fresh DB, three hosts, and a switchable caller permission."""
    dbI = dbinterface()
    # Only the tables used here: other models (refresh_tokens) are not sqlite compatible
    tables = [model.__table__ for model in (Host, QoSPolicy, QoSStatus)]
    Base.metadata.drop_all(dbI.db.engine, tables=tables)
    Base.metadata.create_all(dbI.db.engine, tables=tables)
    for number in (1, 2, 3):
        name = f"host{number}.example.org"
        hostinfo = os.path.join(TMPDIR, f"{name}.json")
        with open(hostinfo, "w", encoding="utf-8") as fd:
            json.dump({"NetInfo": {"interfaces": {"eth0": {"bwParams": {"portSpeed": 100000, "reservedCapacity": 1000}}}}}, fd)
        dbI.insert("hosts", [{"ip": f"10.0.0.{number}", "hostname": name, "insertdate": 1, "updatedate": 1, "hostinfo": hostinfo}])
    caller = {"perm": ADMIN}
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[deps.depGetDBObj] = lambda: dbI
    app.dependency_overrides[deps.depGetConfig] = lambda: {"MAIN": {SITE: {}}}
    app.dependency_overrides[deps.depAuthenticate] = lambda: {"user_info": {"perm": caller["perm"], "preferred_username": "tester"}}
    app.dependency_overrides[deps.BEARER_SCHEME] = lambda: None
    return TestClient(app), caller, dbI


def url(path=""):
    """API url of the QoS endpoints."""
    return f"/api/{SITE}/qos{path}"


def apply(client, hostnames, config=GOOD, baseversion=0):
    """PUT /qos."""
    return client.put(url(), json={"hostnames": hostnames, "config": config, "baseversion": baseversion})


H1, H2 = "host1.example.org", "host2.example.org"


@pytest.mark.parametrize("perm", [READ, WRITE])
def test_admin_endpoints_forbidden(env, perm):
    client, caller, _ = env
    caller["perm"] = perm
    assert client.get(url()).status_code == 403
    assert client.get(url(f"/{H1}")).status_code == 403
    assert apply(client, [H1]).status_code == 403
    assert client.put(url("/state"), json={"hostnames": [H1], "enabled": False}).status_code == 403


def test_agent_endpoints_need_write(env):
    client, caller, _ = env
    caller["perm"] = READ
    assert client.get(url(f"/{H1}/desired")).status_code == 403
    assert client.put(url(f"/{H1}/status"), json={"version": 1, "state": "applied"}).status_code == 403
    caller["perm"] = WRITE
    assert client.get(url(f"/{H1}/desired")).status_code == 200


def test_desired_without_policy(env):
    client, _, _ = env
    assert client.get(url(f"/{H1}/desired")).json() == {"version": 0, "enabled": False, "config": ""}


def test_apply_single_host(env):
    client, _, _ = env
    resp = apply(client, [H1])
    assert resp.status_code == 200
    assert resp.json()["Versions"] == {H1: 1}
    assert client.get(url(f"/{H1}/desired")).json() == {"version": 1, "enabled": True, "config": GOOD}
    out = client.get(url(f"/{H1}")).json()
    assert out["policy"]["version"] == 1 and out["policy"]["author"] == "tester"
    assert out["status"]["state"] == "pending" and out["status"]["version"] == 1
    assert len(out["history"]) == 1
    # Other hosts untouched
    assert client.get(url(f"/{H2}")).json()["policy"] is None


def test_stale_baseversion_is_409(env):
    client, _, _ = env
    assert apply(client, [H1], baseversion=0).status_code == 200
    assert apply(client, [H1], config=GOOD2, baseversion=0).status_code == 409
    assert apply(client, [H1], config=GOOD2, baseversion=1).status_code == 200
    assert client.get(url(f"/{H1}/desired")).json()["version"] == 2


def test_invalid_config_is_400_with_line(env):
    client, _, dbI = env
    resp = apply(client, [H1], config="# ok\nfoo bar\n")
    assert resp.status_code == 400
    assert "line 2" in resp.json()["detail"]
    resp = apply(client, [H1], config=GOOD.replace("eth0", "eth9"))
    assert resp.status_code == 400 and "line 1" in resp.json()["detail"]
    assert apply(client, [H1], config=TOOMUCH).status_code == 400
    assert dbI.get("qospolicies") == []


def test_all_hosts_fan_out(env):
    client, _, dbI = env
    resp = apply(client, ["*"])
    assert resp.status_code == 200
    assert len(resp.json()["Versions"]) == 3
    assert {row["hostname"] for row in dbI.get("qosstatus")} == {"host1.example.org", H2, "host3.example.org"}
    assert all(row["state"] == "pending" for row in dbI.get("qosstatus"))
    listing = client.get(url()).json()["hosts"]
    assert [host["hostname"] for host in listing] == ["host1.example.org", H2, "host3.example.org"]
    assert all(host["config"] == GOOD and host["status"]["state"] == "pending" for host in listing)


def test_all_hosts_uses_max_baseversion_and_per_host_versions(env):
    client, _, _ = env
    assert apply(client, [H1]).status_code == 200
    assert apply(client, [H1], config=GOOD2, baseversion=1).status_code == 200
    assert apply(client, ["*"], baseversion=1).status_code == 409
    resp = apply(client, ["*"], baseversion=2)
    assert resp.json()["Versions"] == {H1: 3, H2: 1, "host3.example.org": 1}


def breakHostinfo(name, content):
    """Overwrite the hostinfo file of a host."""
    with open(os.path.join(TMPDIR, f"{name}.json"), "w", encoding="utf-8") as fd:
        fd.write(content)


def test_all_hosts_bad_host_is_failed_row_others_applied(env):
    client, _, dbI = env
    breakHostinfo(H2, json.dumps({"NetInfo": {"interfaces": {"eth1": {"bwParams": {"portSpeed": 100000, "reservedCapacity": 0}}}}}))
    resp = apply(client, ["*"])
    assert resp.status_code == 200
    assert list(resp.json()["Failed"]) == [H2] and "line 1" in resp.json()["Failed"][H2]
    states = {row["hostname"]: row["state"] for row in dbI.get("qosstatus")}
    assert states == {"host1.example.org": "pending", H2: "failed", "host3.example.org": "pending"}
    assert "unknown device" in client.get(url(f"/{H2}")).json()["status"]["error"]


def test_explicit_hosts_bad_host_rejects_whole_request(env):
    client, _, dbI = env
    breakHostinfo(H2, json.dumps({"NetInfo": {"interfaces": {}}}))
    resp = apply(client, [H1, H2])
    assert resp.status_code == 400 and H2 in resp.json()["detail"]
    assert dbI.get("qospolicies") == []


def test_all_hosts_invalid_everywhere_is_400(env):
    client, _, dbI = env
    assert apply(client, ["*"], config=TOOMUCH).status_code == 400
    assert dbI.get("qospolicies") == []


@pytest.mark.parametrize("content", ['{"NetInfo": {"interfaces": {"eth0": {"bwParams": {"portSpeed": "fast"}}}}}', '{"NetInfo": {"interfaces": []}}', '{"NetInfo": []}', "not json {"])
def test_malformed_hostinfo_is_not_a_500(env, content):
    client, _, _ = env
    breakHostinfo(H1, content)
    assert not hostDevices({"hostinfo": os.path.join(TMPDIR, f"{H1}.json")})
    resp = apply(client, [H1])
    assert resp.status_code == 400 and "unknown device" in resp.json()["detail"]


def test_multi_host_write_is_atomic(env):
    _, _, dbI = env
    # host3 already has v1 in the DB, but the caller thinks it has none (lost race): the whole write must roll back
    dbI.insert("qospolicies", [{"hostname": "host3.example.org", "version": 1, "enabled": True, "config": GOOD, "author": "x", "insertdate": 1}])
    hosts = ["host1.example.org", H2, "host3.example.org"]
    with pytest.raises(HTTPException) as exc:
        writePolicies(dbI, hosts, {}, "tester", lambda _h: (True, GOOD2))
    assert exc.value.status_code == 409
    assert [row["hostname"] for row in dbI.get("qospolicies")] == ["host3.example.org"]
    assert dbI.get("qosstatus") == []


def test_set_status_updates_in_place(env):
    _, _, dbI = env
    setStatus(dbI, H1, 1, "applied", applied={"admin": "x"})
    setStatus(dbI, H1, 2, "pending")
    rows = dbI.get("qosstatus")
    assert len(rows) == 1 and rows[0]["version"] == 2 and rows[0]["state"] == "pending" and rows[0]["applied"] == {"admin": "x"}


def test_body_sizes_are_bounded(env):
    client, _, _ = env
    apply(client, [H1])
    status = url(f"/{H1}/status")
    assert apply(client, [H1], config="#" * 70000, baseversion=1).status_code == 422
    assert client.put(status, json={"version": 1, "state": "failed", "error": "x" * (MAX_ERROR + 1)}).status_code == 422
    assert client.put(status, json={"version": 1, "state": "applied", "applied": {"tc": "x" * 2000000}}).status_code == 422
    assert client.put(status, json={"version": 1, "state": "failed", "error": "x" * MAX_ERROR}).status_code == 200


def test_unknown_host_is_404(env):
    client, _, _ = env
    assert apply(client, ["nope.example.org"]).status_code == 404


def test_state_endpoint(env):
    client, _, _ = env
    body = {"hostnames": [H1], "enabled": False}
    assert client.put(url("/state"), json=body).status_code == 404
    apply(client, [H1])
    resp = client.put(url("/state"), json=body)
    assert resp.status_code == 200 and resp.json()["Versions"] == {H1: 2}
    assert client.get(url(f"/{H1}/desired")).json() == {"version": 2, "enabled": False, "config": GOOD}
    assert [row["version"] for row in client.get(url(f"/{H1}?limit=1")).json()["history"]] == [2]
    # "*" only touches hosts that have a policy
    assert client.put(url("/state"), json={"hostnames": ["*"], "enabled": True}).json()["Versions"] == {H1: 3}


def test_status_report(env):
    client, _, _ = env
    apply(client, [H1])
    apply(client, [H1], config=GOOD2, baseversion=1)
    status = url(f"/{H1}/status")
    applied = {"admin": GOOD2, "tc": {}, "committed": {"eth0": 10000}}
    # Report for an older version is ignored
    resp = client.put(status, json={"version": 1, "state": "applied", "applied": applied})
    assert resp.json() == {"Status": "Ignored"}
    assert client.get(url(f"/{H1}")).json()["status"]["state"] == "pending"
    # Newer than latest, or unknown state, is rejected
    assert client.put(status, json={"version": 3, "state": "applied"}).status_code == 400
    assert client.put(status, json={"version": 2, "state": "bogus"}).status_code == 400
    # Latest version is recorded
    assert client.put(status, json={"version": 2, "state": "applied", "applied": applied}).json() == {"Status": "Recorded"}
    out = client.get(url(f"/{H1}")).json()["status"]
    assert out["state"] == "applied" and out["error"] is None and out["applied"] == applied
    # A failure keeps the last applied info and shows the error
    client.put(status, json={"version": 2, "state": "failed", "error": "fireqos start failed"})
    out = client.get(url(f"/{H1}")).json()["status"]
    assert out["state"] == "failed" and out["error"] == "fireqos start failed" and out["applied"] == applied


def test_status_without_policy_is_400(env):
    client, _, _ = env
    assert client.put(url(f"/{H1}/status"), json={"version": 1, "state": "applied"}).status_code == 400


def test_extra_query_params_rejected(env):
    client, _, _ = env
    assert client.get(url() + "?foo=1").status_code == 422
