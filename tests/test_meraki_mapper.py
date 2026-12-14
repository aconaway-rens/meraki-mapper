"""Tests: python -m unittest discover tests   (from the repo root)

No network, no API key: the client runs against a fake session, and
everything above it runs against samples/demo-snapshot.yaml.
"""

import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
DEMO = os.path.join(ROOT, "samples", "demo-snapshot.yaml")

import meraki_client  # noqa: E402
from meraki_client import DashboardClient, MerakiError, NoApiKey  # noqa: E402
from meraki_ingest import (  # noqa: E402
    ALL_PARTS, WEB_PARTS, MerakiIngestor, is_endpoint, norm_mac, norm_port, parse_link_layer,
    parse_lldp_cdp, plan_parts, scan_organization, without_secrets,
)
from graph_builder import TopologyGraph  # noqa: E402
from snapshot import SnapshotIngestor, yaml_dump, yaml_lines, yaml_load  # noqa: E402
import merakimap  # noqa: E402


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, links=None, reason="OK"):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.links = links or {}
        self.reason = reason
        self.content = b"" if body is None else json.dumps(body).encode()

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    """Answers GETs from a list of (url-substring, response) in order."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
        self.calls.append({"url": url, "params": params, "headers": dict(headers or {}),
                           "allow_redirects": allow_redirects})
        match, response = self.script.pop(0)
        assert match in url, f"expected a call to {match}, got {url}"
        return response

    def __getattr__(self, name):
        # The client must never be able to write.
        if name in ("post", "put", "patch", "delete", "request"):
            raise AssertionError(f"client tried to {name}")
        raise AttributeError(name)


def client(script):
    session = FakeSession(script)
    return DashboardClient(api_key="k" * 40, max_rps=0, session=session, retries=3), session


@mock.patch.object(meraki_client.time, "sleep", lambda s: None)
class ClientTests(unittest.TestCase):
    def test_no_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(NoApiKey):
                DashboardClient()

    def test_bearer_header_and_user_agent_carry_nothing_personal(self):
        c, s = client([("/organizations", FakeResponse(body=[]))])
        c.get("/organizations")
        headers = s.calls[0]["headers"]
        self.assertEqual(headers["Authorization"], "Bearer " + "k" * 40)
        self.assertTrue(headers["User-Agent"].startswith("MerakiMapper/"))

    def test_pagination_follows_link_header_without_repeating_params(self):
        nxt = "https://api.meraki.com/api/v1/organizations/1/devices?perPage=2&startingAfter=B"
        c, s = client([
            ("/devices", FakeResponse(body=[{"serial": "A"}, {"serial": "B"}], links={"next": {"url": nxt}})),
            ("startingAfter=B", FakeResponse(body=[{"serial": "C"}])),
        ])
        items = c.get_all("/organizations/1/devices", per_page=2)
        self.assertEqual([i["serial"] for i in items], ["A", "B", "C"])
        self.assertEqual(s.calls[0]["params"], {"perPage": 2})
        self.assertIsNone(s.calls[1]["params"])

    def test_429_waits_and_retries(self):
        slept = []
        with mock.patch.object(meraki_client.time, "sleep", slept.append):
            c, s = client([
                ("/x", FakeResponse(429, {"errors": ["slow down"]}, headers={"Retry-After": "2"})),
                ("/x", FakeResponse(body={"ok": True})),
            ])
            self.assertEqual(c.get("/x"), {"ok": True})
        self.assertIn(2.0, slept)

    def test_redirect_within_meraki_keeps_the_key(self):
        c, s = client([
            ("/x", FakeResponse(302, headers={"Location": "https://n123.meraki.com/api/v1/x"})),
            ("n123.meraki.com", FakeResponse(body=[1])),
        ])
        self.assertEqual(c.get("/x"), [1])
        self.assertFalse(s.calls[0]["allow_redirects"])
        self.assertIn("Authorization", s.calls[1]["headers"])

    def test_redirect_off_meraki_is_refused(self):
        c, s = client([("/x", FakeResponse(302, headers={"Location": "https://evil.example.com/steal"}))])
        with self.assertRaises(MerakiError) as e:
            c.get("/x")
        self.assertIn("refusing", str(e.exception))
        self.assertEqual(len(s.calls), 1)

    def test_next_link_off_meraki_is_not_followed(self):
        c, s = client([("/x", FakeResponse(body=[1], links={"next": {"url": "https://evil.example.com/p2"}}))])
        self.assertEqual(c.get_all("/x"), [1])
        self.assertEqual(len(s.calls), 1)

    def test_error_text_is_merakis_own(self):
        c, _ = client([("/x", FakeResponse(400, {"errors": ["VLANs are not enabled for this network"]}))])
        with self.assertRaises(MerakiError) as e:
            c.get("/x")
        self.assertEqual(e.exception.status, 400)
        self.assertIn("VLANs are not enabled", e.exception.short)

    def test_only_get_exists(self):
        self.assertFalse(any(hasattr(DashboardClient, m) for m in ("post", "put", "delete", "patch")))


@mock.patch.object(meraki_client.time, "sleep", lambda s: None)
class IngestTests(unittest.TestCase):
    def test_vlans_fall_back_to_single_lan(self):
        c, _ = client([
            ("/appliance/vlans", FakeResponse(400, {"errors": ["VLANs are not enabled for this network"]})),
            ("/appliance/singleLan", FakeResponse(body={"subnet": "10.0.0.0/24", "applianceIp": "10.0.0.1"})),
        ])
        out = MerakiIngestor(c).get_vlans("N_1")
        self.assertFalse(out["vlans_enabled"])
        self.assertEqual(out["vlans"][0]["subnet"], "10.0.0.0/24")

    def test_third_party_secrets_dropped(self):
        c, _ = client([("/thirdPartyVPNPeers", FakeResponse(body={"peers": [{
            "name": "AWS", "publicIp": "198.51.100.1", "secret": "hunter2", "privateSubnets": ["10.9.0.0/16"],
            "ipsecPolicies": {"ikeCipherAlgo": ["aes256"], "psk": "nope"},
        }]}))])
        peers = MerakiIngestor(c).get_third_party_peers("1")
        self.assertNotIn("hunter2", json.dumps(peers))
        self.assertNotIn("nope", json.dumps(peers))
        self.assertEqual(peers[0]["private_subnets"], ["10.9.0.0/16"])

    def test_without_secrets_nested(self):
        self.assertEqual(without_secrets({"a": [{"radiusSecret": 1, "b": 2}], "password": 3}), {"a": [{"b": 2}]})

    def test_parse_link_layer_api_shape(self):
        data = {
            "nodes": [
                {"derivedId": "1", "type": "device", "device": {"serial": "Q-1", "name": "sw"}},
                {"derivedId": "2", "type": "discovered", "mac": "aa:bb",
                 "discovered": {"cdp": {"deviceId": "core-rtr", "platform": "Cisco ISR4331", "address": "10.0.0.1"}}},
            ],
            "links": [{"ends": [
                {"node": {"derivedId": "1"}, "device": {"serial": "Q-1"}, "discovered": {"cdp": {"portId": "Port 48"}}},
                {"node": {"derivedId": "2"}, "discovered": {"cdp": {"portId": "Gi0/0/1"}}},
            ]}],
        }
        out = parse_link_layer(data)
        self.assertEqual(out["nodes"]["2"]["name"], "core-rtr")
        self.assertEqual(out["links"][0]["protocol"], "cdp")
        self.assertEqual(out["links"][0]["a"]["port"], "Port 48")
        self.assertEqual(out["links"][0]["b"]["serial"], None)

    def test_parse_lldp_cdp_api_shape(self):
        # Shape from the getDeviceLldpCdp reference.
        out = parse_lldp_cdp({"sourceMac": "00:11:22:33:44:55", "ports": {
            "8": {"deviceMac": "0C:8D:DB:12:34:56",
                  "lldp": {"systemName": "core-1", "portId": "Gi1/0/8", "managementAddress": "10.0.0.1",
                           "systemDescription": "Cisco IOS XE\nmore", "systemCapabilities": "Router, Bridge",
                           "sourcePort": "8", "portVlan": 10},
                  "cdp": {"deviceId": "core-1.example", "portId": "GigabitEthernet1/0/8",
                          "platform": "cisco C9300-48P", "version": "17.9", "nativeVlan": 10}},
            "10": {"cdp": {"deviceId": "SEP001122334455", "portId": "Port 1", "platform": "Cisco IP Phone 8845",
                           "capabilities": "Host Phone", "address": "10.0.20.5"}},
            "2": {},
        }})
        self.assertEqual([e["port"] for e in out], ["8", "10"])
        core, phone = out
        self.assertEqual((core["name"], core["remote_port"], core["protocol"]), ("core-1", "Gi1/0/8", "lldp+cdp"))
        self.assertEqual((core["platform"], core["mgmt_ip"], core["mac"]), ("cisco C9300-48P", "10.0.0.1", "0c8ddb123456"))
        self.assertFalse(is_endpoint(core))
        self.assertEqual((phone["name"], phone["mgmt_ip"], phone["protocol"]), ("SEP001122334455", "10.0.20.5", "cdp"))
        self.assertTrue(is_endpoint(phone))

    def test_port_and_mac_spellings(self):
        self.assertEqual(norm_port("GigabitEthernet1/0/8"), norm_port("Gi1/0/8"))
        self.assertEqual(norm_port("Port 8"), norm_port("8"))
        self.assertNotEqual(norm_port("Gi1/0/8"), norm_port("Te1/0/8"))
        self.assertEqual(norm_mac("0c8d.db12.3456"), "0c8ddb123456")
        self.assertIsNone(norm_mac("core-switch-01"))
        self.assertIsNone(norm_mac("SEP001122334455"))

    def test_neighbors_one_call_per_device_and_partial_failure(self):
        c, s = client([
            ("/devices/Q1/lldpCdp", FakeResponse(body={"ports": {"1": {"lldp": {"systemName": "x", "portId": "2"}}}})),
            ("/devices/Q2/lldpCdp", FakeResponse(status=404, body={"errors": ["Not found"]}, reason="Not Found")),
        ])
        with mock.patch("meraki_ingest.ThreadPoolExecutor") as pool:
            pool.return_value.__enter__.return_value.map = map
            out = MerakiIngestor(c).get_neighbors("N_1", ["Q1", "Q2"])
        self.assertEqual(list(out["by_device"]), ["Q1"])
        self.assertEqual(len(out["errors"]), 1)

    def test_neighbors_asked_only_of_gear_that_has_ports(self):
        nets = [{"id": "N1", "name": "a", "product_types": ["camera", "switch"]},
                {"id": "N2", "name": "b", "product_types": ["camera"]}]
        devs = [{"serial": "S1", "network_id": "N1", "product_type": "switch"},
                {"serial": "C1", "network_id": "N1", "product_type": "camera"},
                {"serial": "C2", "network_id": "N2", "product_type": "camera"}]
        jobs = [(n["id"], part, extra) for n, part, extra in plan_parts(nets, devs, ["neighbors"])]
        self.assertEqual(jobs, [("N1", "neighbors", (["S1"],))])

    def test_part_failure_is_a_warning_not_a_crash(self):
        ing = SnapshotIngestor(DEMO, warn=lambda m: None)
        org = [o for o in ing.get_organizations() if o["name"] == "Example Retail"][0]
        real = ing.get_firewall

        def flaky(network_id):
            if network_id.endswith("100003"):
                raise MerakiError("boom", 500)
            return real(network_id)
        ing.get_firewall = flaky
        scan = scan_organization(ing, org, ["firewall"])
        self.assertTrue(any("Branch Chicago firewall" in w for w in scan["warnings"]))
        self.assertIn("firewall", scan["per_network"]["L_646829496481100002"])


class YamlTests(unittest.TestCase):
    def test_round_trip_tricky_scalars(self):
        value = {"a": ["yes", "no", "1.0", "0x1f", "2026-11-30", "", " lead", "trail ", "x: y", "#hash",
                       None, True, 7, 1.5, "VLAN(30).*", "Q2HQ-MX01-0001", "10.0.0.0/8"],
                 "12": {"nested": [{"k": "v"}, []]}, "e": {}}
        self.assertEqual(yaml_load("\n".join(yaml_lines(value))), value)

    def test_demo_snapshot_round_trips(self):
        with open(DEMO, encoding="utf-8") as f:
            data = yaml_load(f.read())
        self.assertEqual(yaml_load(yaml_dump(data)), data)


class GraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ing = SnapshotIngestor(DEMO, warn=lambda m: None)
        cls.scans = [scan_organization(ing, o, WEB_PARTS) for o in ing.get_organizations()]
        cls.graph = TopologyGraph()
        cls.graph.build_from_scans(cls.scans)

    def edges(self, kind):
        return [e for e in self.graph.edges.values() if e.type == kind]

    def test_planted_problems_found(self):
        g = self.graph
        states = sorted(e.data["state"] for e in self.edges("autovpn"))
        self.assertEqual(states, ["down", "down", "one_sided", "up", "up", "up", "up", "up"])
        probs = {n.data["name"]: n.data["problems"] for n in g.nodes.values()
                 if n.type == "network" and n.data.get("problems")}
        self.assertIn("Branch St Louis", probs)
        self.assertTrue(any("overlaps" in p for p in probs["Branch Austin"]))
        self.assertTrue(g.nodes["net_L_646829496481100099"].data["external"])
        unused = [n for n in g.nodes.values() if n.type == "vpn_peer" and n.data["unused"]]
        self.assertEqual([n.data["name"] for n in unused], ["Partner-SFTP"])

    def test_spoke_points_at_hub(self):
        e = next(e for e in self.edges("autovpn") if "Q2CH" in e.source and "Q2HQ" in e.target)
        self.assertEqual(e.data["state"], "up")

    def test_tunnels_land_on_the_ha_primary(self):
        ends = {e.source for e in self.edges("autovpn")} | {e.target for e in self.edges("autovpn")}
        self.assertIn("dev_Q2HQ-MX01-0001", ends)
        self.assertNotIn("dev_Q2HQ-MX02-0002", ends)

    def test_cross_network_link(self):
        self.assertTrue(any(e.source == "dev_Q2WH-SW01-0001" and e.target == "dev_Q2HQ-CORE-0001"
                            for e in self.edges("link")))

    def test_non_meraki_neighbours(self):
        # Each once, whether the link-layer topology, a port report, or both saw it.
        names = sorted(n.data["name"] for n in self.graph.nodes.values() if n.type == "neighbor")
        self.assertEqual(names, ["dc-n9k-01", "dc-n9k-02", "hq-dist-c9300", "legacy-asa", "pbx-01",
                                 "stl-closet-sw"])

    def links_between(self, a, b):
        return [e for e in self.edges("link") if {e.source, e.target} == {a, b}]

    def test_one_edge_per_cable(self):
        g = self.graph
        asa = next(n.id for n in g.nodes.values() if n.data.get("name") == "legacy-asa")
        # Link-layer says Gi1/1, CDP on the port says GigabitEthernet1/1: one cable.
        (edge,) = self.links_between("dev_Q2HQ-CORE-0001", asa)
        self.assertEqual(sorted(edge.data["sources"]), ["ports", "topology"])
        # Reported by the switch, the AP and the link-layer topology, with
        # the AP's port spelled two ways.
        self.assertEqual(len(self.links_between("dev_Q2HQ-ACC1-0001", "dev_Q2HQ-AP01-0001")), 1)
        # Two real cables to the distribution switch stay two.
        dist = next(n.id for n in g.nodes.values() if n.data.get("name") == "hq-dist-c9300")
        ports = sorted(e.data["source_port"] for e in self.links_between("dev_Q2HQ-CORE-0001", dist))
        self.assertEqual(ports, ["45", "46"])

    def test_phones_listed_not_drawn(self):
        g = self.graph
        self.assertFalse(any("SEP" in (n.data.get("name") or "") for n in g.nodes.values()))
        acc = g.nodes["dev_Q2HQ-ACC1-0001"].data
        self.assertEqual(acc["endpoint_count"], 3)
        self.assertEqual(sum(1 for e in acc["neighbors"] if e["endpoint"]), 3)
        self.assertTrue(next(e for e in acc["neighbors"] if e["port"] == "49")["meraki"])

    def test_single_org_drops_the_org_box(self):
        g = TopologyGraph()
        g.build_from_scans(self.scans[:1])
        self.assertFalse(any(n.type == "organization" for n in g.nodes.values()))
        self.assertTrue(all(n.parent is None or n.parent in g.nodes for n in g.nodes.values()))

    def test_every_parent_and_endpoint_exists(self):
        g = self.graph
        self.assertTrue(all(n.parent is None or n.parent in g.nodes for n in g.nodes.values()))
        self.assertTrue(all(e.source in g.nodes and e.target in g.nodes for e in g.edges.values()))


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = merakimap.main(list(argv) + ["--file", DEMO, "-o", "json"])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_vpn_problems(self):
        rows = self.run_cli("vpn", "--org", "*", "--network", "*", "--problems")
        self.assertEqual(sorted(r["network"] + ">" + r["peer"] for r in rows), sorted([
            "HQ>Branch Denver", "HQ>Branch Retired", "Datacenter>Branch Austin",
            "Datacenter>Azure-VNG", "Branch Denver>HQ", "Branch St Louis>(none)"]))

    def test_overlaps_see_networks_outside_the_selection(self):
        rows = self.run_cli("vlans", "--org", "Example Retail", "--network", "Branch Chicago", "--overlaps")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["overlaps"], ["Branch Austin 10.30.1.0/24"])

    def test_firewall_first_match_semantics_kept_in_order(self):
        rows = self.run_cli("firewall", "--org", "Example Retail", "--network", "HQ", "--port", "23")
        self.assertEqual([r["index"] for r in rows], [1, 3])
        rows = self.run_cli("firewall", "--org", "Example Retail", "--network", "HQ", "--defaults",
                            "--policy", "allow", "--src", "10.10.10.5")
        self.assertEqual([r["index"] for r in rows], [2, 4])

    def test_neighbor_names_cross_networks(self):
        rows = self.run_cli("neighbors", "--org", "Example Retail", "--network", "Warehouse", "--device", "hq-core-01")
        self.assertEqual(rows[0]["device"], "wh-sw-01")
        self.assertEqual(rows[0]["neighbor"], "hq-core-01")

    def test_neighbors_from_ports_and_endpoint_filter(self):
        rows = self.run_cli("neighbors", "--org", "Example Retail", "--network", "Datacenter", "--non-meraki")
        self.assertEqual(sorted((r["device"], r["port"], r["neighbor"]) for r in rows),
                         [("dc-sw-01", "48", "dc-n9k-01"), ("dc-sw-02", "48", "dc-n9k-02")])
        rows = self.run_cli("neighbors", "--org", "Example Retail", "--network", "HQ", "--non-meraki",
                            "--no-endpoints")
        self.assertEqual(sorted({r["neighbor"] for r in rows}), ["hq-dist-c9300", "legacy-asa", "pbx-01"])

    def test_appliance_commands_skip_appliance_less_networks(self):
        rows = self.run_cli("uplinks", "--org", "Example Retail", "--network", "*")
        self.assertNotIn("Warehouse", {r["network"] for r in rows})


class AppTests(unittest.TestCase):
    """The web app with no API key and no MERAKI_SNAPSHOT: the demo is one click away."""

    def setUp(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("MERAKI_DASHBOARD_API_KEY", "MERAKI_API_KEY", "MERAKI_SNAPSHOT")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        import app as webapp
        self.webapp = webapp
        # Whatever key app/.env holds on this machine, act as if there's none.
        nokey = mock.patch.object(webapp, "MerakiIngestor", side_effect=NoApiKey("No Meraki API key"))
        nokey.start()
        self.addCleanup(nokey.stop)
        webapp._ingestor = None
        webapp.current_graph = None
        self.addCleanup(setattr, webapp, "_ingestor", None)
        self.client = webapp.app.test_client()

    def test_no_key_offers_the_demo(self):
        res = self.client.get("/api/identity")
        self.assertEqual(res.status_code, 503)
        self.assertTrue(res.get_json()["demo_available"])

    def test_demo_then_back_to_api(self):
        self.assertEqual(self.client.post("/api/source", json={"source": "demo"}).status_code, 200)
        ident = self.client.get("/api/identity").get_json()
        self.assertEqual(ident["source"], "snapshot")
        scan = self.client.post("/api/scan", json={"org_ids": ["100001"]}).get_json()
        self.assertEqual(scan["status"], "success")
        # No key, so back to the API fails and the demo stays in place.
        self.assertEqual(self.client.post("/api/source", json={"source": "api"}).status_code, 503)
        self.assertEqual(self.client.get("/api/identity").get_json()["source"], "snapshot")

    def test_source_takes_no_path(self):
        res = self.client.post("/api/source", json={"source": "/etc/passwd"})
        self.assertEqual(res.status_code, 400)


class SnapshotTests(unittest.TestCase):
    def test_not_a_snapshot(self):
        from snapshot import SnapshotError
        path = os.path.join(ROOT, "tests", "_not_a_snapshot.yaml")
        with open(path, "w") as f:
            f.write("- just: a report\n")
        try:
            with self.assertRaises(SnapshotError):
                SnapshotIngestor(path)
        finally:
            os.remove(path)

    def test_export_shape_matches_playback(self):
        """snapshot_organization over a snapshot reproduces the snapshot's own record."""
        from snapshot import snapshot_organization
        ing = SnapshotIngestor(DEMO, warn=lambda m: None)
        org = ing.get_organizations()[0]
        record = snapshot_organization(ing, org)
        original = ing.orgs[org["id"]]
        for key in ("networks", "devices", "uplinks", "vpn_statuses", "third_party_peers", "per_network"):
            self.assertEqual(record[key], original[key], key)
        self.assertEqual(set(ALL_PARTS) >= set(next(iter(record["per_network"].values()))), True)


if __name__ == "__main__":
    unittest.main()
