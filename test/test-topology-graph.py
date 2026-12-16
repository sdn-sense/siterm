"""Regression tests for the topology graph API and its edge data."""

import asyncio
import json
import os
import tempfile
import unittest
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
        from SiteFE.REST import Topo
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

    def test_legacy_archify_route_is_removed(self):
        """The graph API supersedes the legacy HTML renderer and its endpoint."""
        self.assertNotIn("/{sitename}/topo/archify", {route.path for route in Topo.router.routes})


if __name__ == "__main__":
    unittest.main()
