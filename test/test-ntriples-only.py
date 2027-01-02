# pylint: disable=line-too-long
"""Unit tests for N-Triples as the only RDF format for models and deltas.

Self-contained: uses an in-memory SQLite database, no SiteFE instance required.

Run:
    source dev-env.sh
    cd test
    python3 -m unittest test-ntriples-only
"""

import base64
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from rdflib import Graph
from rdflib.compare import isomorphic
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.ext.compiler import compiles


@compiles(LONGTEXT, "sqlite")
def _longtextSqlite(_type, _compiler, **_kw):
    """Render MySQL LONGTEXT as TEXT on SQLite."""
    return "TEXT"


os.environ["DATABASE_URL"] = "sqlite://"

# pylint: disable=wrong-import-position
from SiteRMLibs.CustomExceptions import NotFoundError
from SiteRMLibs.DBBackend import dbinterface  # skipcq: FLK-E402
from SiteRMLibs.DBModels import REGISTRY, Base  # skipcq: FLK-E402
from SiteRMLibs.MainUtilities import (  # skipcq: FLK-E402
    getFileContentAsJson,
    parseRDFFile,
)

# REST, LookUpService and PolicyService read the startup config, Git config, auth keys and DB at import; stub those.
with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
        mock.patch("SiteFE.PolicyService.stateMachine.StateMachine"),
        mock.patch("SiteRMLibs.Auth.AuthHandler"),
    ):
        from SiteFE.LookUpService.lookup import LookUpService
        from SiteFE.PolicyService import policyService
        from SiteFE.REST import Model
        from SiteFE.REST.dependencies import apiReadDeps

SITENAME = "T0_TEST"
DELTA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "multiple-connections.ntriples")


class FormatCase(unittest.TestCase):  # skipcq: PTC-W0046
    """One delta graph written as N-Triples, Turtle and JSON-LD."""

    def setUp(self):
        """Write the delta graph as N-Triples, Turtle and JSON-LD into a temp directory."""
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.tmp.cleanup)
        self.graph = Graph().parse(DELTA_FILE, format="ntriples")
        self.files = {}
        for fmt in ("ntriples", "turtle", "json-ld"):
            self.files[fmt] = self.write(f"delta.{fmt}", self.graph.serialize(format=fmt))

    def write(self, name, content):
        """Write content to a file in the temp directory and return its path."""
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as fd:
            fd.write(content)
        return path


class ParseRDFFileTest(FormatCase):
    """parseRDFFile accepts N-Triples only."""

    def test_ntriples(self):
        """An N-Triples file parses to the same graph."""
        self.assertTrue(isomorphic(parseRDFFile(self.files["ntriples"]), self.graph))

    def test_other_formats_rejected(self):
        """Turtle and JSON-LD raise NotFoundError naming N-Triples."""
        for fmt in ("turtle", "json-ld"):
            with self.subTest(fmt=fmt), self.assertRaises(NotFoundError) as ctx:
                parseRDFFile(self.files[fmt])
            self.assertIn("N-Triples", str(ctx.exception))

    def test_missing_file(self):
        """A missing file raises NotFoundError."""
        with self.assertRaises(NotFoundError):
            parseRDFFile(os.path.join(self.tmp.name, "nope"))


class SaveModelTest(FormatCase):
    """LookUpService.saveModel writes a single N-Triples file."""

    def test_single_file(self):
        """No format siblings are written and the returned content matches the file."""
        path = os.path.join(self.tmp.name, "model.mrml")
        content = LookUpService.saveModel(SimpleNamespace(newGraph=self.graph), path)
        self.assertEqual(sorted(os.listdir(self.tmp.name)), sorted(["model.mrml"] + [os.path.basename(f) for f in self.files.values()]))
        with open(path, encoding="utf-8") as fd:
            self.assertEqual(fd.read(), content)
        self.assertTrue(isomorphic(parseRDFFile(path), self.graph))


class ModelEndpointTest(FormatCase):
    """GET /api/{sitename}/models serves N-Triples and rejects other rdfformat values."""

    def setUp(self):
        """Create an SQLite file database holding one N-Triples model."""
        super().setUp()
        # TestClient serves requests from another thread, and each in-memory SQLite connection is a separate empty database.
        with mock.patch.dict(os.environ, {"DATABASE_URL": f"sqlite:///{self.tmp.name}/db.sqlite"}):
            dbI = dbinterface()
        Base.metadata.create_all(dbI.db.engine, tables=[REGISTRY["models"].__table__])
        dbI.insert("models", [{"uid": "m1", "insertdate": 1000, "fileloc": self.files["ntriples"]}])
        app = FastAPI()
        app.include_router(Model.router, prefix="/api")
        app.dependency_overrides[apiReadDeps] = lambda: {"dbI": dbI, "config": {"MAIN": {SITENAME: {}}}}
        self.client = TestClient(app)
        with open(self.files["ntriples"], encoding="utf-8") as fd:
            self.content = fd.read()

    def get(self, path):
        """GET a JSON response."""
        return self.client.get(f"/api/{SITENAME}/{path}", headers={"accept": "application/json"})

    def test_default_and_explicit_ntriples(self):
        """No rdfformat and rdfformat=ntriples both return the stored N-Triples file."""
        for query in ("", "&rdfformat=ntriples"):
            with self.subTest(query=query):
                resp = self.get(f"models?current=true&summary=false&encode=false{query}")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()[0]["model"], self.content)
        resp = self.get("models/m1?rdfformat=ntriples")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["model"], self.content)

    def test_encoded(self):
        """encode=true returns the N-Triples file base64 encoded."""
        resp = self.get("models/m1?encode=true")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(base64.b64decode(resp.json()["model"]).decode("utf-8"), self.content)

    def test_other_formats_rejected(self):
        """turtle and json-ld are rejected on both model endpoints."""
        for fmt in ("turtle", "json-ld"):
            for path in (f"models?current=true&rdfformat={fmt}", f"models/m1?rdfformat={fmt}"):
                with self.subTest(path=path):
                    self.assertEqual(self.get(path).status_code, 422)


class AcceptDeltaTest(FormatCase):
    """PolicyService.acceptDelta fails a non N-Triples delta instead of raising."""

    def accept(self, fmt):
        """Run acceptDelta on an addition delta in fmt; return (result, stateMachine mock)."""
        with open(self.files[fmt], encoding="utf-8") as fd:
            request = self.write("request.json", json.dumps({"uid": "d1", "content": {"addition": fd.read()}}))
        police = policyService.PolicyService.__new__(policyService.PolicyService)
        police.logger = mock.Mock()
        police.dbI = mock.Mock()
        police.stateMachine = mock.Mock()
        police.conflictChecker = mock.Mock()
        police.siteDB = mock.Mock(getFileContentAsJson=getFileContentAsJson)
        with (
            mock.patch.object(police, "_refreshHosts"),
            mock.patch.object(police, "getSavedPrefixes", create=True),
            mock.patch.object(police, "parseModel", return_value={}),
            mock.patch.object(policyService, "getCurrentModel", return_value=(None, Graph())),
            mock.patch.object(policyService, "getActiveDeltas", return_value={"output": {}}),
            mock.patch.object(police, "_addAllPendingDeltas", side_effect=lambda graph: graph),
        ):
            return police.acceptDelta(request), police.stateMachine

    def test_ntriples_accepted(self):
        """An N-Triples delta is accepted."""
        out, stateMachine = self.accept("ntriples")
        self.assertEqual(out["State"], "accepted")
        stateMachine.accepting.assert_called_once()
        stateMachine.failed.assert_not_called()

    def test_turtle_failed(self):
        """A Turtle delta ends in failed state with an N-Triples error."""
        out, stateMachine = self.accept("turtle")
        self.assertEqual(out["State"], "failed")
        self.assertIn("N-Triples", out["Error"]["errMsg"])
        stateMachine.failed.assert_called_once()
        stateMachine.accepting.assert_not_called()


if __name__ == "__main__":
    unittest.main()
