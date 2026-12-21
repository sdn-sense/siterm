"""Regression tests for the topology graph API and its edge data."""

import asyncio
import json
import os
import tempfile
import unittest
from html.parser import HTMLParser
from unittest import mock

with tempfile.NamedTemporaryFile("w", suffix=".yaml") as _conf:
    _conf.write("SITENAME: T0_TEST\n")
    _conf.flush()
    with (
        mock.patch.dict(os.environ, {"SITERM_CONFIG_FILE": _conf.name}),
        mock.patch("SiteRMLibs.GitConfig.getGitConfig", return_value={}),
        mock.patch("SiteRMLibs.MainUtilities.getDBConnObj"),
        mock.patch("SiteRMLibs.Auth.AuthHandler"),
    ):
        from SiteFE.REST import Intent, Topo
        from SiteRMLibs.TopologyGraph import buildGraph


def _switch(links):
    """Make a switch with local port, peer and peer port tuples."""
    return {
        "DeviceInfo": {"type": "switch", "errors": 0},
        "topo": {port: {"device": peer, "port": peerPort} for port, peer, peerPort in links},
    }


class StubDB:  # pylint: disable=too-few-public-methods
    """Database stub with no active deltas or service states."""

    @staticmethod
    def get(_table, **_kwargs):
        """Return no rows."""
        return []


class TopologyGraphTest(unittest.TestCase):
    """Graph endpoints and physical-edge metadata."""

    def test_translated_vlans_stay_on_their_physical_edges(self):
        """A 100-to-200 translation labels the first edge 100 and the second 200."""
        topology = {
            "a": _switch([("a-out", "b", "b-in")]),
            "b": _switch([("b-out", "c", "c-in")]),
            "c": _switch([]),
        }
        path = {
            "id": "connection",
            "state": "activated",
            "aliases": [],
            "hops": {
                "a": {"a_out": {"port": "a-out", "vlan": 100}},
                "b": {
                    "b_in": {"port": "b-in", "vlan": 100},
                    "b_out": {"port": "b-out", "vlan": 200},
                },
                "c": {"c_in": {"port": "c-in", "vlan": 200}},
            },
        }
        graph = buildGraph(topology, "T0_TEST", {"path": path})
        vlans = {frozenset((edge["source"], edge["target"])): edge["vlans"] for edge in graph["edges"]}
        self.assertEqual(vlans[frozenset(("a", "b"))], ["100"])
        self.assertEqual(vlans[frozenset(("b", "c"))], ["200"])

    def test_edge_ids_do_not_collide_when_names_contain_separators(self):
        """Pairs that previously both became a--b--c receive distinct IDs."""
        topology = {
            "a": _switch([("p1", "b--c", "p1")]),
            "a--b": _switch([("p1", "c", "p1")]),
            "b--c": _switch([]),
            "c": _switch([]),
        }
        edges = buildGraph(topology, "T0_TEST")["edges"]
        self.assertEqual(len(edges), 2)
        self.assertEqual(len({edge["id"] for edge in edges}), 2)

    def test_graph_response_is_not_cached(self):
        """Authenticated graph responses retain the legacy no-store policy."""
        request = mock.Mock(headers={"accept": "application/json"})
        topology = {"sw1": _switch([])}
        with mock.patch.object(Topo, "checkSite"), mock.patch.object(Topo, "loadTopology", return_value=topology):
            response = asyncio.run(Topo.getgraph(request, "T0_TEST", switch=None, server=None, path=None, deps={"dbI": StubDB()}))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(set(json.loads(response.body)), {"name", "subtitle", "status", "nodes", "edges"})

    def test_legacy_archify_route_is_kept_but_deprecated(self):
        """The graph API supersedes the legacy HTML renderer; its endpoint stays, marked deprecated, until the sunset date."""
        routes = {route.path: route for route in Topo.router.routes}
        self.assertTrue(routes["/{sitename}/topo/archify"].deprecated)

    def test_intent_api_imports_graph_support(self):
        """Loading the intent API must not require the deleted renderer, and preview graph JSON must exist."""
        routes = {route.path for route in Intent.router.routes}
        self.assertIn("/{sitename}/topo/graph/preview", routes)
        self.assertIn("/{sitename}/intents/{intent_id}/archify", routes)

    def test_preview_path_becomes_graph_json(self):
        """Preview hops produce the same graph schema and VLAN labels as the actual site graph."""
        topology = {
            "sw1": {"DeviceInfo": {"type": "switch", "errors": 0}, "topo": {"p1": {"device": "host1", "port": {}, "localport": "h1", "bandwidth": 100000}}},
            "host1": {"DeviceInfo": {"type": "server"}, "topo": {}},
        }
        with mock.patch.object(Intent, "loadTopology", return_value=topology):
            graph = Intent._pathGraph({"dbI": StubDB()}, "T0_TEST", "preview", [("sw1", "p1"), ("host1", "h1")], 800)  # pylint: disable=protected-access
        self.assertEqual(set(graph), {"name", "subtitle", "status", "nodes", "edges"})
        self.assertEqual({node["id"] for node in graph["nodes"]}, {"sw1", "host1"})
        self.assertEqual(graph["edges"][0]["vlans"], ["800"])

    def test_stored_intent_graph_uses_its_saved_path(self):
        """Saved intent diagrams do not depend on an active-delta connection or the old HTML renderer."""
        topology = {
            "sw1": {"DeviceInfo": {"type": "switch", "errors": 0}, "topo": {"p1": {"device": "host1", "port": {}, "localport": "h1", "bandwidth": 100000}}},
            "host1": {"DeviceInfo": {"type": "server"}, "topo": {}},
        }
        row = {"uid": "saved-intent", "resolved": json.dumps({"connections": [{"path": [{"node": "sw1", "port": "p1"}, {"node": "host1", "port": "h1"}], "vlan_tag": 900}]})}
        request = mock.Mock(headers={"accept": "application/json"})
        with mock.patch.object(Intent, "_getRow", return_value=row), mock.patch.object(Intent, "loadTopology", return_value=topology):
            response = asyncio.run(Intent.getIntentGraphData(request, "T0_TEST", row["uid"], {"dbI": StubDB(), "config": {"MAIN": {"T0_TEST": {}}}}))
        graph = json.loads(response.body)
        self.assertEqual({node["id"] for node in graph["nodes"]}, {"sw1", "host1"})
        self.assertEqual(graph["edges"][0]["vlans"], ["900"])
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_deprecated_archify_route_returns_the_same_graph_with_sunset_headers(self):
        """The old URL still answers 200 HTML with the graph embedded, and says when it goes away."""
        topology = {"sw1": _switch([("p1", "host1", "eth0")]), "host1": {"DeviceInfo": {"type": "server"}, "topo": {}}}
        deps = {"dbI": StubDB(), "config": {"MAIN": {"T0_TEST": {}}}}
        with mock.patch.object(Topo, "loadTopology", return_value=topology), mock.patch.object(Topo, "checkSite"):
            graph = Topo.siteGraph(deps, "T0_TEST", None, None, None)
            response = asyncio.run(Topo.getarchify("T0_TEST", None, None, None, "graph", deps))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["deprecation"], "true")
        self.assertEqual(response.headers["sunset"], Topo.ARCHIFY_SUNSET)
        self.assertEqual(response.headers["link"], '</api/T0_TEST/topo/graph>; rel="successor-version"')
        self.assertEqual(response.headers["cache-control"], "no-store")

        class Body(HTMLParser):
            """Read the embedded graph from the page body."""

            data = ""

            def handle_starttag(self, tag, attrs):
                """Keep the body's data-graph attribute."""
                if tag == "body":
                    self.data = dict(attrs)["data-graph"] or ""

        parser = Body()
        parser.feed(response.body.decode())
        self.assertEqual(json.loads(parser.data), graph)

    def test_graph_page_safely_passes_json_to_the_sandboxed_viewer(self):
        """URL and body attributes carry only the graph request, never user data as new markup."""

        class Parser(HTMLParser):
            """Collect tag attributes to validate the graph-page interface."""

            def __init__(self):
                """Initialize the collected tag attributes."""
                super().__init__()
                self.attributes = {}

            def handle_starttag(self, tag, attrs):
                """Collect this opening tag's attributes."""
                self.attributes.setdefault(tag, []).append(dict(attrs))

        expected = {"path": [{"node": "sw1", "port": "</script>port"}], "vlan_tag": 123}
        parser = Parser()
        parser.feed(Topo.graphPage("/api/T0_TEST/topo/graph/preview", "POST", expected))
        self.assertEqual(parser.attributes["iframe"][0]["sandbox"], "allow-scripts allow-downloads")
        self.assertEqual(parser.attributes["script"][0]["src"], "/assets/js/page/topoframe.js")
        self.assertEqual(json.loads(parser.attributes["body"][0]["data-body"]), expected)
        self.assertEqual(len(parser.attributes["script"]), 1)


if __name__ == "__main__":
    unittest.main()
