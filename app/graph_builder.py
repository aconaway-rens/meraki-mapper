"""Build the topology graph from organization scans.

Nesting: organization (when several) > network > devices. Edges:

- ``link``: a physical LLDP/CDP adjacency, between Meraki devices or from one
  to a neighbour it discovered (an ISP router, a core switch, a firewall).
  Two sources feed it: the network's link-layer topology, and what each
  device hears on each of its ports. The same cable reported by both, or by
  both ends, is one edge.
- ``autovpn``: an AutoVPN tunnel between two networks' appliances, one edge
  per pair, judged from both sides' reachability.
- ``third_party_vpn``: an appliance's IPsec tunnel to a non-Meraki peer.
"""

import logging
from typing import Any, Dict, List, Optional

from meraki_ingest import PRODUCT_TIER, find_vpn_overlaps, is_endpoint, norm_mac, norm_port, vpn_subnets

logger = logging.getLogger(__name__)

def re_ident(text: Any) -> str:
    """A string safe inside a node ID."""
    import re
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(text or "unknown"))[:60]


class GraphNode:
    def __init__(self, node_id: str, node_type: str, label: str, parent: Optional[str] = None,
                 data: Optional[Dict[str, Any]] = None):
        self.id = node_id
        self.type = node_type
        self.label = label
        self.parent = parent
        self.data = data or {}

    def to_dict(self) -> Dict[str, Any]:
        result = {"id": self.id, "type": self.type, "label": self.label, "data": self.data}
        if self.parent:
            result["parent"] = self.parent
        return result


class GraphEdge:
    def __init__(self, edge_id: str, source: str, target: str, edge_type: str,
                 data: Optional[Dict[str, Any]] = None):
        self.id = edge_id
        self.source = source
        self.target = target
        self.type = edge_type
        self.data = data or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "source": self.source, "target": self.target,
                "type": self.type, "data": self.data}


def device_label(dev: Dict[str, Any], uplinks: Optional[Dict[str, Any]] = None) -> str:
    """Name, model, and the address worth reading off the diagram.

    An appliance shows each WAN uplink and its state instead of a LAN IP:
    which uplink is carrying traffic, and which has failed, is the thing to
    see at a glance on the edge of a site.
    """
    lines = [dev.get("name") or dev.get("serial") or "unnamed"]
    model = dev.get("model") or ""
    if uplinks and uplinks.get("ha_enabled") and uplinks.get("ha_role"):
        model = f"{model} · HA {uplinks['ha_role']}"
    lines.append(model)
    if uplinks and uplinks.get("uplinks"):
        for u in uplinks["uplinks"]:
            status = (u.get("status") or "").lower()
            if status == "not connected":
                continue
            addr = u.get("public_ip") or u.get("ip") or ""
            text = f"{u.get('interface', 'wan')} {status}"
            if status in ("active", "ready") and addr:
                text = f"{u.get('interface', 'wan')} {addr}" + ("" if status == "active" else " (ready)")
            lines.append(text)
    elif dev.get("lan_ip"):
        lines.append(dev["lan_ip"])
    if dev.get("status") not in (None, "online", "unknown"):
        lines.append(dev["status"].upper())
    return "\n".join(lines[:5])


class TopologyGraph:
    def __init__(self):
        self.nodes: Dict[str, GraphNode] = {}
        self.edges: Dict[str, GraphEdge] = {}
        self.edge_counter = 0
        self.warnings: List[str] = []
        # serial -> node ID, across every scanned org, so a link can find a
        # device in a neighbouring network.
        self.device_nodes: Dict[str, str] = {}
        # MAC -> serial for every scanned device: how a port's LLDP/CDP
        # neighbour is recognised as a Meraki device.
        self.device_macs: Dict[str, str] = {}
        # Unordered node pair -> link edge IDs, to merge repeat reports.
        self.link_index: Dict[frozenset, List[str]] = {}
        # (network ID, "mac:..." or "name:...") -> neighbour node ID.
        self.neighbor_keys: Dict[tuple, str] = {}

    def add_node(self, node_id: str, node_type: str, label: str, parent: Optional[str] = None,
                 data: Optional[Dict[str, Any]] = None) -> GraphNode:
        node = GraphNode(node_id, node_type, label, parent, data)
        self.nodes[node_id] = node
        return node

    def add_edge(self, source: str, target: str, edge_type: str,
                 data: Optional[Dict[str, Any]] = None) -> GraphEdge:
        edge_id = f"edge_{self.edge_counter}"
        self.edge_counter += 1
        edge = GraphEdge(edge_id, source, target, edge_type, data)
        self.edges[edge_id] = edge
        return edge

    # ----------------------------------------------------------- build ---

    def build_from_scans(self, scans: List[Dict[str, Any]]) -> None:
        """One graph from one or more organization scans.

        With a single organization the org box is left out, as Azure
        Mapper leaves out a lone subscription: it would only frame the page.
        """
        for scan in scans:
            org_node = self._add_org(scan)
            self._build_one(scan, org_node)
            for w in scan.get("warnings", []):
                self.warnings.append(f"{scan['organization_name']}: {w}" if len(scans) > 1 else w)

        orgs = [n for n in self.nodes.values() if n.type == "organization"]
        if len(scans) == 1 and len(orgs) == 1:
            for node in self.nodes.values():
                if node.parent == orgs[0].id:
                    node.parent = None
            del self.nodes[orgs[0].id]

    def _add_org(self, scan: Dict[str, Any]) -> str:
        node_id = f"org_{scan['organization_id']}"
        self.add_node(node_id, "organization", scan["organization_name"], data={
            "org_id": scan["organization_id"], "name": scan["organization_name"],
        })
        return node_id

    def _build_one(self, scan: Dict[str, Any], org_node: str) -> None:
        org_id = scan["organization_id"]
        org_name = scan["organization_name"]
        per_network = scan.get("per_network", {})
        uplinks_by_serial = {u["serial"]: u for u in scan.get("uplinks", [])}
        status_by_net = {s["network_id"]: s for s in scan.get("vpn_statuses", [])}
        overlaps = find_vpn_overlaps(scan)
        net_names = dict(scan.get("all_network_names") or {})
        net_names.update({n["id"]: n["name"] for n in scan.get("networks", [])})

        devices_by_net: Dict[str, List[Dict[str, Any]]] = {}
        for dev in scan.get("devices", []):
            devices_by_net.setdefault(dev.get("network_id"), []).append(dev)

        appliance_of: Dict[str, str] = {}

        for net in scan.get("networks", []):
            net_id = net["id"]
            net_node = f"net_{net_id}"
            parts = per_network.get(net_id, {})
            devices = sorted(
                devices_by_net.get(net_id, []),
                key=lambda d: (PRODUCT_TIER.get(d.get("product_type"), 4), (d.get("name") or d.get("serial") or "").lower()),
            )
            s2s = parts.get("site_to_site") or {}
            status = status_by_net.get(net_id) or {}
            mode = s2s.get("mode") or status.get("mode") or "none"
            hubs = [net_names.get(h["hub_id"], h["hub_id"]) for h in s2s.get("hubs", [])]

            type_counts: Dict[str, int] = {}
            offline = 0
            for d in devices:
                kind = d.get("product_type") or "other"
                type_counts[kind] = type_counts.get(kind, 0) + 1
                if d.get("status") in ("offline", "alerting"):
                    offline += 1

            problems = []
            if mode == "spoke" and "site_to_site" in parts and not s2s.get("hubs"):
                problems.append("AutoVPN spoke with no hubs")
            for o in overlaps.get(net_id, []):
                problems.append(f"VPN subnet {o['subnet']} overlaps {o['network']} {o['other']}")

            label = net["name"]
            if mode in ("hub", "spoke"):
                label += f"\nAutoVPN {mode}"
            self.add_node(net_node, "network", label, parent=org_node, data={
                "network_id": net_id,
                "name": net["name"],
                "org_id": org_id,
                "org_name": org_name,
                "product_types": net.get("product_types", []),
                "tags": net.get("tags", []),
                "time_zone": net.get("time_zone"),
                "vpn_mode": mode,
                "hubs": hubs,
                "vpn_subnets": vpn_subnets(scan, net_id),
                "vlans_enabled": (parts.get("vlans") or {}).get("vlans_enabled"),
                "vlans": (parts.get("vlans") or {}).get("vlans"),
                "static_routes": parts.get("static_routes"),
                "type_counts": type_counts,
                "device_count": len(devices),
                "offline_count": offline,
                "problems": problems,
                "external": False,
            })

            for dev in devices:
                serial = dev["serial"]
                kind = dev.get("product_type") or "other"
                tier = PRODUCT_TIER.get(kind, 4)
                up = uplinks_by_serial.get(serial) if kind == "appliance" else None
                node_id = f"dev_{serial}"
                self.add_node(node_id, "device", device_label(dev, up), parent=net_node, data={
                    "serial": serial,
                    "name": dev.get("name") or serial,
                    "model": dev.get("model"),
                    "product_type": kind,
                    "tier": tier,
                    # Appliances stay drawn when a busy network collapses:
                    # its tunnels need an end to land on.
                    "collapsible": tier != 0,
                    "status": dev.get("status") or "unknown",
                    "lan_ip": dev.get("lan_ip"),
                    "public_ip": dev.get("public_ip"),
                    "firmware": dev.get("firmware"),
                    "mac": dev.get("mac"),
                    "tags": dev.get("tags", []),
                    "address": dev.get("address"),
                    "uplinks": (up or {}).get("uplinks"),
                    "ha_role": (up or {}).get("ha_role") if (up or {}).get("ha_enabled") else None,
                })
                self.device_nodes[serial] = node_id
                if norm_mac(dev.get("mac")):
                    self.device_macs[norm_mac(dev.get("mac"))] = serial

            appliance_of[net_id] = self._primary_appliance(net_id, devices, status, uplinks_by_serial)

        # Links after every device exists: an AP in a wireless network can
        # hang off a switch in another network of the same org.
        for net in scan.get("networks", []):
            topo = per_network.get(net["id"], {}).get("topology")
            if topo:
                self._add_links(net["id"], topo)
        for net in scan.get("networks", []):
            heard = per_network.get(net["id"], {}).get("neighbors")
            if heard:
                self._add_port_neighbors(net["id"], heard, devices_by_net.get(net["id"], []))

        self._add_autovpn(scan, org_node, appliance_of, net_names)
        self._add_third_party(scan, org_node, appliance_of)

    @staticmethod
    def _primary_appliance(net_id, devices, status, uplinks_by_serial) -> Optional[str]:
        """The appliance a network's tunnels terminate on.

        The VPN status names it outright. Failing that, the HA primary, then
        the first appliance. A warm spare carries no tunnels while healthy.
        """
        appliances = [d for d in devices if d.get("product_type") == "appliance"]
        if status.get("serial") and any(d["serial"] == status["serial"] for d in appliances):
            return f"dev_{status['serial']}"
        for d in appliances:
            if (uplinks_by_serial.get(d["serial"]) or {}).get("ha_role") == "primary":
                return f"dev_{d['serial']}"
        return f"dev_{appliances[0]['serial']}" if appliances else None

    def _neighbor_node(self, net_id: str, ident: str, info: Dict[str, Any]) -> str:
        """The node for something LLDP/CDP saw that isn't a scanned device.

        Found again by MAC or by name, so the link-layer topology and a
        port's own report of the same box share one card per network.
        """
        mac = norm_mac(info.get("mac"))
        name = (info.get("name") or "").strip()
        keys = [(net_id, f"mac:{mac}")] if mac else []
        if name:
            keys.append((net_id, f"name:{name.lower()}"))
        node_id = next((self.neighbor_keys[k] for k in keys if k in self.neighbor_keys), None)
        if node_id is None:
            node_id = f"nbr_{net_id}_{ident}"
            name = name or info.get("mac") or ident
            self.add_node(node_id, "neighbor", "", parent=f"net_{net_id}", data={
                "name": name, "platform": "", "mgmt_ip": "", "mac": info.get("mac"),
                "serial": None, "tier": 4, "collapsible": True,
            })
        data = self.nodes[node_id].data
        # Fill in what this report knows that the last didn't.
        for field in ("platform", "mgmt_ip", "mac", "version", "capabilities", "description"):
            if info.get(field) and not data.get(field):
                data[field] = info[field]
        for k in keys:
            self.neighbor_keys.setdefault(k, node_id)
        platform = (data.get("platform") or "").splitlines()[0][:40] if data.get("platform") else ""
        self.nodes[node_id].label = "\n".join(p for p in (data["name"], platform, data.get("mgmt_ip") or "") if p)
        return node_id

    def _link(self, a: str, pa: Optional[str], b: str, pb: Optional[str], protocol: Optional[str],
              source: str) -> None:
        """One edge per cable, however many times it's reported.

        A report matches an existing edge between the same two nodes when a
        port both name agrees, or when neither names the same end. One
        agreeing end is enough: an AP calls its own port "wired0" in one API
        and "0" in another, but the switch port is the same. Two cables
        between one pair differ at both ends, so they stay two edges.
        """
        if not a or not b or a == b:
            return
        pa = str(pa) if pa not in (None, "") else None
        pb = str(pb) if pb not in (None, "") else None
        for eid in self.link_index.get(frozenset((a, b)), []):
            edge = self.edges[eid]
            ports = {edge.source: edge.data.get("source_port"), edge.target: edge.data.get("target_port")}
            compared = [norm_port(new) == norm_port(ports[node])
                        for node, new in ((a, pa), (b, pb)) if new and ports.get(node)]
            if compared and not any(compared):
                continue
            for node, new in ((a, pa), (b, pb)):
                key = "source_port" if node == edge.source else "target_port"
                if new and not edge.data.get(key):
                    edge.data[key] = new
            protocols = set(filter(None, (edge.data.get("protocol") or "").split("+")))
            protocols.update(filter(None, (protocol or "").split("+")))
            edge.data["protocol"] = "+".join(sorted(protocols))
            if source not in edge.data["sources"]:
                edge.data["sources"].append(source)
            edge.data["label"] = f"{edge.data.get('source_port') or '?'} — {edge.data.get('target_port') or '?'}"
            return
        edge = self.add_edge(a, b, "link", {
            "protocol": protocol,
            "source_port": pa,
            "target_port": pb,
            "label": f"{pa or '?'} — {pb or '?'}",
            "sources": [source],
        })
        self.link_index.setdefault(frozenset((a, b)), []).append(edge.id)

    def _add_links(self, net_id: str, topo: Dict[str, Any]) -> None:
        """Links from a network's link-layer topology."""
        nodes = topo.get("nodes") or {}

        def end_node(end: Dict[str, Any]) -> Optional[str]:
            serial = end.get("serial")
            if serial and serial in self.device_nodes:
                return self.device_nodes[serial]
            info = nodes.get(end.get("node")) or {}
            if info.get("serial") and info["serial"] in self.device_nodes:
                return self.device_nodes[info["serial"]]
            # Something LLDP/CDP saw that isn't a device in this scan.
            return self._neighbor_node(net_id, str(end.get("node")), {
                **info, "name": info.get("name") or end.get("node") or "neighbour"})

        for link in topo.get("links") or []:
            self._link(end_node(link["a"]), link["a"].get("port"), end_node(link["b"]), link["b"].get("port"),
                       link.get("protocol"), "topology")

    def _add_port_neighbors(self, net_id: str, heard: Dict[str, Any], devices: List[Dict[str, Any]]) -> None:
        """Links from what each device hears on its own ports.

        A neighbour is a scanned Meraki device when its MAC is one, or when
        it advertises a management IP that a device in this network has
        (LAN IPs repeat between branches, so only within the network).
        Phones and hosts are listed on the device, not drawn.
        """
        by_ip = {d["lan_ip"]: d["serial"] for d in devices if d.get("lan_ip")}
        for serial, entries in (heard.get("by_device") or {}).items():
            local = self.device_nodes.get(serial)
            if not local:
                continue
            listed = []
            for e in entries or []:
                remote_serial = self.device_macs.get(e.get("mac") or "") or by_ip.get(e.get("mgmt_ip") or "")
                if remote_serial == serial:
                    remote_serial = None
                remote = self.device_nodes.get(remote_serial) if remote_serial else None
                endpoint = not remote and is_endpoint(e)
                listed.append({
                    "port": e.get("port"), "protocol": e.get("protocol"),
                    "name": self.nodes[remote].data.get("name") if remote else e.get("name"),
                    "remote_port": e.get("remote_port"), "platform": e.get("platform"),
                    "mgmt_ip": e.get("mgmt_ip"), "native_vlan": e.get("native_vlan"),
                    "capabilities": e.get("capabilities"), "meraki": bool(remote), "endpoint": endpoint,
                })
                if endpoint:
                    continue
                if not remote:
                    ident = e.get("mac") or re_ident(e.get("name") or e.get("port"))
                    remote = self._neighbor_node(net_id, ident, e)
                self._link(local, e.get("port"), remote, e.get("remote_port"), e.get("protocol"), "ports")
            self.nodes[local].data["neighbors"] = listed
            self.nodes[local].data["endpoint_count"] = sum(1 for x in listed if x["endpoint"])

    def _external_network(self, org_node: str, net_id: str, name: str) -> str:
        """A placeholder for a VPN peer network this scan didn't read."""
        node_id = f"net_{net_id}"
        if node_id not in self.nodes:
            self.add_node(node_id, "network", f"{name or net_id}\nnot scanned", parent=org_node, data={
                "network_id": net_id, "name": name or net_id, "external": True,
                "vpn_mode": "unknown", "device_count": 0, "problems": [],
            })
        return node_id

    def _add_autovpn(self, scan, org_node, appliance_of, net_names) -> None:
        """One edge per AutoVPN pair, judged from what each side reports.

        Each appliance's VPN status lists its Meraki peers and whether it can
        reach each one. Both sides reachable is healthy; either side
        unreachable is down. A peer whose own status was read but doesn't
        list this network is seen from one side only. A peer outside the scan
        can only be judged by this side's word.
        """
        statuses = {s["network_id"]: s for s in scan.get("vpn_statuses", [])}
        scanned = {n["id"] for n in scan.get("networks", [])}
        pairs: Dict[frozenset, Dict[str, Any]] = {}

        for net_id, status in statuses.items():
            if net_id not in scanned:
                continue
            for peer in status.get("meraki_peers", []):
                peer_id = peer.get("network_id")
                if not peer_id or peer_id == net_id:
                    continue
                pair = pairs.setdefault(frozenset((net_id, peer_id)), {"sides": {}, "names": {}})
                pair["sides"][net_id] = peer.get("reachability") or "unknown"
                pair["names"][peer_id] = peer.get("network_name") or net_names.get(peer_id) or peer_id

        for key, pair in pairs.items():
            a, b = sorted(key)
            ends = {}
            for net_id in (a, b):
                if net_id in scanned:
                    ends[net_id] = appliance_of.get(net_id) or f"net_{net_id}"
                else:
                    ends[net_id] = self._external_network(org_node, net_id, pair["names"].get(net_id))

            modes = {n: (statuses.get(n) or {}).get("mode") or
                     (self.nodes.get(f"net_{n}").data.get("vpn_mode") if f"net_{n}" in self.nodes else None)
                     for n in (a, b)}
            # Draw spoke -> hub, so arrows point at the hubs.
            src, dst = (a, b)
            if modes.get(a) == "hub" and modes.get(b) == "spoke":
                src, dst = b, a

            sides = pair["sides"]
            values = list(sides.values())
            remote_scanned = a in scanned and b in scanned
            if "unreachable" in values:
                state, label = "down", "AutoVPN unreachable"
            elif remote_scanned and len(sides) < 2:
                missing = a if a not in sides else b
                state = "one_sided"
                label = "AutoVPN seen one side" if missing in statuses else "AutoVPN (no status from one side)"
            elif all(v == "reachable" for v in values):
                state, label = "up", "AutoVPN"
            else:
                state, label = "unknown", "AutoVPN status unknown"
            if not remote_scanned and state == "up":
                label = "AutoVPN (remote not scanned)"

            self.add_edge(ends[src], ends[dst], "autovpn", {
                "state": state,
                "label": label,
                "hub_mesh": modes.get(a) == "hub" and modes.get(b) == "hub",
                "remote_scanned": remote_scanned,
                "sides": [{"network_id": n, "network": net_names.get(n) or pair["names"].get(n) or n,
                           "reachability": sides.get(n, "not reported")} for n in (src, dst)],
                "source_network": src,
                "target_network": dst,
            })

    def _add_third_party(self, scan, org_node, appliance_of) -> None:
        configured = scan.get("third_party_peers", [])
        statuses = [s for s in scan.get("vpn_statuses", []) if s["network_id"] in appliance_of]
        names = [p["name"] for p in configured]
        for s in statuses:
            for p in s.get("third_party_peers", []):
                if p.get("name") and p["name"] not in names:
                    names.append(p["name"])
        if not names:
            return

        group = f"tpgroup_{scan['organization_id']}"
        self.add_node(group, "peer_group", "Non-Meraki VPN peers", parent=org_node, data={})
        by_name = {p["name"]: p for p in configured}
        peer_nodes = {}
        for name in names:
            cfg = by_name.get(name, {})
            node_id = f"tp_{scan['organization_id']}_{name}"
            subnets = cfg.get("private_subnets") or []
            label = "\n".join(x for x in (
                name, cfg.get("public_ip") or "",
                ", ".join(subnets[:2]) + (f" +{len(subnets) - 2}" if len(subnets) > 2 else ""),
            ) if x)
            self.add_node(node_id, "vpn_peer", label, parent=group, data={
                "name": name,
                "public_ip": cfg.get("public_ip"),
                "private_subnets": subnets,
                "ike_version": cfg.get("ike_version"),
                "ipsec_policies_preset": cfg.get("ipsec_policies_preset"),
                "network_tags": cfg.get("network_tags"),
                "configured": name in by_name,
                "unused": True,
            })
            peer_nodes[name] = node_id

        for s in statuses:
            src = appliance_of.get(s["network_id"])
            if not src:
                continue
            for p in s.get("third_party_peers", []):
                target = peer_nodes.get(p.get("name"))
                if not target:
                    continue
                self.nodes[target].data["unused"] = False
                reach = p.get("reachability") or "unknown"
                self.add_edge(src, target, "third_party_vpn", {
                    "state": {"reachable": "up", "unreachable": "down"}.get(reach, "unknown"),
                    "reachability": reach,
                    "label": "IPsec" if reach == "reachable" else f"IPsec {reach}",
                })

    # ---------------------------------------------------------- export ---

    def to_cytoscape_format(self) -> Dict[str, List[Dict[str, Any]]]:
        elements = []
        for node_id, node in self.nodes.items():
            data = {"id": node_id, "label": node.label, "type": node.type, **node.data}
            if node.parent:
                data["parent"] = node.parent
            elements.append({"data": data})
        for edge in self.edges.values():
            elements.append({"data": {
                "id": edge.id, "source": edge.source, "target": edge.target,
                "type": edge.type, **edge.data,
            }})
        return {"elements": elements}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nodes": {nid: node.to_dict() for nid, node in self.nodes.items()},
            "edges": {eid: edge.to_dict() for eid, edge in self.edges.items()},
            "warnings": self.warnings,
        }
