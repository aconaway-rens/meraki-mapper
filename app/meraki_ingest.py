"""Meraki Dashboard discovery: organizations, networks, devices, links, VPN.

Every getter returns plain dicts and lists in this app's own field names
(snake_case, flattened), so the graph builder and the CLI never see the API's
shapes, and a snapshot written by ``merakimap export`` can stand in for the
live API by answering the same getters (see ``snapshot.SnapshotIngestor``).

Organization-wide endpoints are preferred wherever Meraki has one — a single
call for every device's status, every appliance's uplinks, every network's VPN
state — because the rate limit is per organization and per-network calls are
what make a big organization slow. Per-network calls are made only for the
networks asked for, and only the kinds the caller needs.
"""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Optional

from meraki_client import DashboardClient, MerakiError

logger = logging.getLogger(__name__)

# Never carried into output: a VPN pre-shared key or RADIUS secret written into
# a CSV or YAML file is a credential leak.
SECRET_KEY = re.compile(r"secret|psk|password|passphrase|sharedkey", re.IGNORECASE)

# Per-network parts. The web app draws these; the CLI and export add the
# rest. Each needs a product type in the network to be worth asking for.
WEB_PARTS = ("vlans", "site_to_site", "static_routes", "topology", "neighbors")
ALL_PARTS = WEB_PARTS + ("firewall",)
APPLIANCE_PARTS = {"vlans", "site_to_site", "static_routes", "firewall"}

# Devices whose ports are asked what LLDP/CDP hears on them, one call each.
# Cameras and sensors hang off a switch port the switch already reports.
NEIGHBOR_KINDS = {"appliance", "switch", "wireless", "cellularGateway"}

# Draw order inside a network: the edge of the network first, access last.
PRODUCT_TIER = {
    "appliance": 0, "cellularGateway": 0,
    "switch": 1,
    "wireless": 2,
    "camera": 3, "sensor": 3,
}


def without_secrets(value: Any) -> Any:
    """``value`` with every secret-looking key removed, at any depth."""
    if isinstance(value, dict):
        return {k: without_secrets(v) for k, v in value.items() if not SECRET_KEY.search(str(k))}
    if isinstance(value, list):
        return [without_secrets(v) for v in value]
    return value


def _list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def norm_mac(value: Any) -> Optional[str]:
    """A MAC address as 12 lowercase hex digits, or None if it isn't one.

    LLDP chassis IDs and CDP device IDs are often a MAC in some spelling
    ("0c8d.db12.3456", "0C-8D-DB-12-34-56"); often they're a hostname.
    """
    if not value:
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", str(value))
    stripped = re.sub(r"[\s:.\-]", "", str(value))
    if len(digits) != 12 or len(stripped) != 12:
        return None
    return digits.lower()


_PORT_PREFIXES = (
    ("hundredgigabitethernet", "hu"), ("fortygigabitethernet", "fo"), ("twentyfivegige", "twe"),
    ("tengigabitethernet", "te"), ("twogigabitethernet", "tw"), ("gigabitethernet", "gi"),
    ("fastethernet", "fa"), ("ethernet", "eth"), ("port-channel", "po"),
)


def norm_port(value: Any) -> str:
    """A port name to compare two reports of the same port by.

    Meraki says "8" or "Port 8"; CDP says "GigabitEthernet1/0/8" where LLDP
    says "Gi1/0/8". Lowercased, "port" dropped, long names shortened.
    """
    text = re.sub(r"\s+", "", str(value or "")).lower()
    text = re.sub(r"^port", "", text)
    for long, short in _PORT_PREFIXES:
        if text.startswith(long):
            return short + text[len(long):]
    return text


def is_endpoint(entry: Dict[str, Any]) -> bool:
    """A phone or a host, not network gear: listed, but not drawn.

    Judged from the advertised capabilities. A device that advertises none
    is assumed to be gear — better drawn once too often than missed.
    """
    caps = str(entry.get("capabilities") or "").lower()
    if not caps:
        return False
    # Phones advertise Bridge too, for the PC port behind them.
    if "phone" in caps:
        return True
    if any(word in caps for word in ("router", "bridge", "switch", "wlan", "access point", "repeater")):
        return False
    return any(word in caps for word in ("station", "host"))


def parse_lldp_cdp(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten /devices/{serial}/lldpCdp into one entry per local port.

    A port that hears both LLDP and CDP from the same neighbour gets one
    entry with both protocols; each field takes LLDP's word first, except
    platform and version, which only CDP says plainly.
    """
    out = []
    ports = data.get("ports") if isinstance(data, dict) else None
    for key, info in (ports or {}).items():
        info = info or {}
        lldp = info.get("lldp") or {}
        cdp = info.get("cdp") or {}
        if not lldp and not cdp:
            continue
        description = str(lldp.get("systemDescription") or "")
        mac = norm_mac(info.get("deviceMac")) or norm_mac(lldp.get("chassisId")) or norm_mac(cdp.get("deviceId"))
        out.append({
            "port": str(lldp.get("sourcePort") or cdp.get("sourcePort") or key),
            "protocol": "+".join(p for p, d in (("lldp", lldp), ("cdp", cdp)) if d),
            "name": lldp.get("systemName") or cdp.get("deviceId") or info.get("deviceMac") or "",
            "remote_port": str(lldp.get("portId") or cdp.get("portId") or ""),
            "port_description": lldp.get("portDescription") or "",
            "platform": cdp.get("platform") or cdp.get("model") or (description.splitlines()[0] if description else ""),
            "description": description,
            "version": cdp.get("version") or "",
            "mgmt_ip": lldp.get("managementAddress") or cdp.get("address") or "",
            "mac": mac,
            "native_vlan": cdp.get("nativeVlan") or lldp.get("portVlan"),
            "capabilities": lldp.get("systemCapabilities") or cdp.get("capabilities") or "",
        })
    out.sort(key=lambda e: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", e["port"])])
    return out


def _split(value: Any) -> List[str]:
    """Meraki writes address and port lists as "a,b,c" strings."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [part.strip() for part in str(value).split(",") if part.strip()]


class MerakiIngestor:
    """Reads the Dashboard API through a GET-only client."""

    def __init__(self, client: Optional[DashboardClient] = None):
        self.client = client or DashboardClient()

    # ------------------------------------------------------- who are we ---

    def get_identity(self) -> Dict[str, Any]:
        """The admin the API key belongs to."""
        me = self.client.get("/administered/identities/me") or {}
        return {"name": me.get("name"), "email": me.get("email")}

    def describe(self) -> Dict[str, Any]:
        """For the sidebar: who the key belongs to and how many orgs it sees."""
        try:
            me = self.get_identity()
        except MerakiError as e:
            # Older keys and some regions lack this endpoint; the org list
            # still proves the key works.
            if e.status not in (403, 404):
                raise
            me = {}
        orgs = self.get_organizations()
        return {
            "authenticated": True,
            "source": "api",
            "identity": me.get("name") or me.get("email") or "API key",
            "email": me.get("email"),
            "base_url": self.client.base_url,
            "organization_count": len(orgs),
        }

    # ---------------------------------------------------- organizations ---

    def get_organizations(self) -> List[Dict[str, Any]]:
        orgs = []
        for org in _list(self.client.get_all("/organizations", per_page=9000)):
            api = org.get("api") or {}
            orgs.append({
                "id": str(org.get("id")),
                "name": org.get("name") or str(org.get("id")),
                # An org with API access turned off answers every call with
                # 404, so the picker shows it but doesn't select it.
                "api_enabled": bool(api.get("enabled", True)),
                "licensing": (org.get("licensing") or {}).get("model"),
                "region": ((org.get("cloud") or {}).get("region") or {}).get("name"),
            })
        return orgs

    def get_networks(self, org_id: str) -> List[Dict[str, Any]]:
        networks = []
        for net in _list(self.client.get_all(f"/organizations/{org_id}/networks", per_page=100000)):
            networks.append({
                "id": net.get("id"),
                "name": net.get("name") or net.get("id"),
                "product_types": sorted(net.get("productTypes") or []),
                "tags": sorted(net.get("tags") or []),
                "time_zone": net.get("timeZone"),
                "notes": net.get("notes") or "",
                "is_bound_to_template": bool(net.get("isBoundToConfigTemplate")),
            })
        return networks

    def get_devices(self, org_id: str) -> List[Dict[str, Any]]:
        """Every device, with its status joined on.

        Inventory and status are separate org-wide calls; a key that can read
        one can nearly always read the other, but if statuses fail the devices
        are still listed, with status ``unknown``.
        """
        devices = _list(self.client.get_all(f"/organizations/{org_id}/devices", per_page=1000))
        try:
            statuses = _list(self.client.get_all(
                f"/organizations/{org_id}/devices/statuses", per_page=1000,
            ))
        except MerakiError as e:
            logger.warning(f"Device statuses unavailable for org {org_id}: {e.short}")
            statuses = []
        by_serial = {s.get("serial"): s for s in statuses}

        out = []
        for dev in devices:
            serial = dev.get("serial")
            st = by_serial.get(serial, {})
            out.append({
                "serial": serial,
                "name": dev.get("name") or "",
                "model": dev.get("model") or "",
                "product_type": dev.get("productType") or st.get("productType") or "",
                "network_id": dev.get("networkId"),
                "mac": dev.get("mac"),
                "lan_ip": dev.get("lanIp") or st.get("lanIp"),
                "firmware": dev.get("firmware"),
                "tags": sorted(dev.get("tags") or []),
                "address": dev.get("address") or "",
                "status": st.get("status") or "unknown",
                "public_ip": st.get("publicIp"),
                "wan1_ip": st.get("wan1Ip"),
                "wan2_ip": st.get("wan2Ip"),
                "gateway": st.get("gateway"),
                "last_reported_at": st.get("lastReportedAt"),
            })
        return out

    def get_uplinks(self, org_id: str) -> List[Dict[str, Any]]:
        """Each appliance's WAN uplinks, live: active, ready, failed, not connected."""
        out = []
        for entry in _list(self.client.get_all(
            f"/organizations/{org_id}/appliance/uplink/statuses", per_page=1000,
        )):
            ha = entry.get("highAvailability") or {}
            out.append({
                "network_id": entry.get("networkId"),
                "serial": entry.get("serial"),
                "model": entry.get("model"),
                "ha_enabled": bool(ha.get("enabled")),
                "ha_role": ha.get("role"),
                "uplinks": [{
                    "interface": u.get("interface"),
                    "status": u.get("status"),
                    "ip": u.get("ip"),
                    "gateway": u.get("gateway"),
                    "public_ip": u.get("publicIp"),
                    "dns": [d for d in (u.get("primaryDns"), u.get("secondaryDns")) if d],
                    "assigned_by": u.get("ipAssignedBy"),
                } for u in _list(entry.get("uplinks"))],
            })
        return out

    def get_vpn_statuses(self, org_id: str) -> List[Dict[str, Any]]:
        """AutoVPN as each appliance sees it: its mode, and every peer's reachability."""
        out = []
        for entry in _list(self.client.get_all(
            f"/organizations/{org_id}/appliance/vpn/statuses", per_page=300,
        )):
            out.append({
                "network_id": entry.get("networkId"),
                "network_name": entry.get("networkName"),
                "serial": entry.get("deviceSerial"),
                "device_status": entry.get("deviceStatus"),
                "mode": entry.get("vpnMode"),
                "exported_subnets": [s.get("subnet") for s in _list(entry.get("exportedSubnets")) if s.get("subnet")],
                "meraki_peers": [{
                    "network_id": p.get("networkId"),
                    "network_name": p.get("networkName"),
                    "reachability": p.get("reachability") or "unknown",
                } for p in _list(entry.get("merakiVpnPeers"))],
                "third_party_peers": [{
                    "name": p.get("name"),
                    "public_ip": p.get("publicIp"),
                    "reachability": p.get("reachability") or "unknown",
                } for p in _list(entry.get("thirdPartyVpnPeers"))],
            })
        return out

    def get_third_party_peers(self, org_id: str) -> List[Dict[str, Any]]:
        """Non-Meraki IPsec peers as configured. Pre-shared keys are dropped."""
        data = self.client.get(f"/organizations/{org_id}/appliance/vpn/thirdPartyVPNPeers") or {}
        out = []
        for peer in _list(data.get("peers")):
            peer = without_secrets(peer)
            out.append({
                "name": peer.get("name"),
                "public_ip": peer.get("publicIp") or peer.get("publicHostname"),
                "remote_id": peer.get("remoteId"),
                "local_id": peer.get("localId"),
                "private_subnets": _list(peer.get("privateSubnets")),
                "ike_version": str(peer.get("ikeVersion") or "1"),
                "ipsec_policies_preset": peer.get("ipsecPoliciesPreset") or ("custom" if peer.get("ipsecPolicies") else "default"),
                "ipsec_policies": peer.get("ipsecPolicies") or {},
                "network_tags": _list(peer.get("networkTags")),
            })
        return out

    # -------------------------------------------------------- per network ---

    def get_vlans(self, network_id: str) -> Dict[str, Any]:
        """The appliance's VLANs, or its single LAN when VLANs are off."""
        try:
            vlans = _list(self.client.get(f"/networks/{network_id}/appliance/vlans"))
        except MerakiError as e:
            # "VLANs are not enabled for this network" — a single flat LAN.
            if e.status != 400:
                raise
            lan = self.client.get(f"/networks/{network_id}/appliance/singleLan") or {}
            return {"vlans_enabled": False, "vlans": [{
                "id": None, "name": "Single LAN",
                "subnet": lan.get("subnet"), "appliance_ip": lan.get("applianceIp"),
                "dhcp": None, "group_policy_id": None,
            }]}
        return {"vlans_enabled": True, "vlans": [{
            "id": v.get("id"),
            "name": v.get("name") or "",
            "subnet": v.get("subnet"),
            "appliance_ip": v.get("applianceIp"),
            "dhcp": v.get("dhcpHandling"),
            "group_policy_id": v.get("groupPolicyId"),
        } for v in vlans]}

    def get_site_to_site(self, network_id: str) -> Dict[str, Any]:
        """AutoVPN as configured: mode, the hubs a spoke uses, subnets in VPN."""
        data = self.client.get(f"/networks/{network_id}/appliance/vpn/siteToSiteVpn") or {}
        return {
            "mode": data.get("mode") or "none",
            "hubs": [{"hub_id": h.get("hubId"), "default_route": bool(h.get("useDefaultRoute"))}
                     for h in _list(data.get("hubs"))],
            "subnets": [{"subnet": s.get("localSubnet"), "use_vpn": bool(s.get("useVpn"))}
                        for s in _list(data.get("subnets"))],
        }

    def get_static_routes(self, network_id: str) -> List[Dict[str, Any]]:
        return [{
            "name": r.get("name") or "",
            "subnet": r.get("subnet"),
            "gateway_ip": r.get("gatewayIp"),
            "gateway_vlan_id": r.get("gatewayVlanId"),
            "enabled": bool(r.get("enabled", True)),
        } for r in _list(self.client.get(f"/networks/{network_id}/appliance/staticRoutes"))]

    def get_firewall(self, network_id: str) -> List[Dict[str, Any]]:
        """L3 outbound rules in evaluation order; the last is Meraki's default."""
        data = self.client.get(f"/networks/{network_id}/appliance/firewall/l3FirewallRules") or {}
        rules = _list(data.get("rules"))
        out = []
        for i, r in enumerate(rules, 1):
            comment = r.get("comment") or ""
            out.append({
                "index": i,
                "policy": (r.get("policy") or "").lower(),
                "protocol": (r.get("protocol") or "any").lower(),
                "src": _split(r.get("srcCidr")),
                "src_port": _split(r.get("srcPort")),
                "dst": _split(r.get("destCidr")),
                "dst_port": _split(r.get("destPort")),
                "comment": comment,
                # Meraki appends its allow-all as the last rule, always.
                "default": i == len(rules) and comment.lower().startswith("default rule"),
                "syslog": bool(r.get("syslogEnabled")),
            })
        return out

    def get_topology(self, network_id: str) -> Dict[str, Any]:
        """LLDP/CDP links in a network, Meraki devices and discovered neighbours."""
        data = self.client.get(f"/networks/{network_id}/topology/linkLayer") or {}
        return parse_link_layer(data)

    def get_device_neighbors(self, serial: str) -> List[Dict[str, Any]]:
        """What LLDP and CDP hear on each of one device's ports."""
        return parse_lldp_cdp(self.client.get(f"/devices/{serial}/lldpCdp") or {})

    def get_neighbors(self, network_id: str, serials: Optional[List[str]] = None) -> Dict[str, Any]:
        """Per-port LLDP/CDP neighbours of each listed device in a network.

        One call per device — Meraki has no network-wide form — four at a
        time under the client's shared throttle. A device that can't be read
        (offline too long, a model without the endpoint) is listed in
        ``errors``; only if every one fails does the part fail.
        """
        serials = list(serials or [])
        by_device: Dict[str, List[Dict[str, Any]]] = {}
        errors: List[str] = []
        first: Optional[MerakiError] = None

        def one(serial):
            try:
                return serial, self.get_device_neighbors(serial), None
            except MerakiError as e:
                return serial, None, e

        with ThreadPoolExecutor(max_workers=4) as pool:
            for serial, ports, error in pool.map(one, serials):
                if error:
                    first = first or error
                    errors.append(f"{serial}: {error.short}")
                else:
                    by_device[serial] = ports
        if serials and not by_device and first:
            raise first
        return {"by_device": by_device, "errors": errors}


def parse_link_layer(data: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten /topology/linkLayer into nodes keyed by derivedId, and links.

    A node is a Meraki device (it has a serial) or something its LLDP/CDP saw
    — a core switch, a phone, an ISP router — named from what it advertised.
    Each end of a link carries the port on that end's side.
    """
    nodes: Dict[str, Dict[str, Any]] = {}
    for node in _list(data.get("nodes")):
        key = str(node.get("derivedId") or node.get("mac") or "")
        if not key:
            continue
        device = node.get("device") or {}
        found = node.get("discovered") or {}
        lldp = found.get("lldp") or {}
        cdp = found.get("cdp") or {}
        if device.get("serial"):
            nodes[key] = {"serial": device["serial"], "name": device.get("name")}
        else:
            nodes[key] = {
                "serial": None,
                "name": lldp.get("systemName") or cdp.get("deviceId") or node.get("mac") or key,
                "platform": cdp.get("platform") or lldp.get("systemDescription") or "",
                "mgmt_ip": lldp.get("managementAddress") or cdp.get("address") or "",
                "mac": node.get("mac"),
            }

    links = []
    for link in _list(data.get("links")):
        ends = []
        protocol = None
        for end in _list(link.get("ends"))[:2]:
            key = str((end.get("node") or {}).get("derivedId") or "")
            found = end.get("discovered") or {}
            port = ((found.get("lldp") or {}).get("portId")
                    or (found.get("cdp") or {}).get("portId"))
            if found.get("lldp"):
                protocol = protocol or "lldp"
            elif found.get("cdp"):
                protocol = protocol or "cdp"
            serial = (end.get("device") or {}).get("serial") or (nodes.get(key) or {}).get("serial")
            ends.append({"node": key, "serial": serial, "port": str(port) if port is not None else None})
        if len(ends) == 2 and ends[0]["node"] and ends[1]["node"]:
            links.append({"a": ends[0], "b": ends[1], "protocol": protocol or "lldp"})
    return {"nodes": nodes, "links": links, "errors": [str(e) for e in _list(data.get("errors"))]}


# ------------------------------------------------------------------ scan ---

def _wants(part: str, network: Dict[str, Any]) -> bool:
    if part in APPLIANCE_PARTS:
        return "appliance" in network["product_types"]
    if part == "neighbors":
        return bool(NEIGHBOR_KINDS & set(network["product_types"]))
    return True


def plan_parts(networks: List[Dict[str, Any]], devices: List[Dict[str, Any]],
               parts: Iterable[str]) -> List[tuple]:
    """(network, part, extra args) for each per-network read worth making."""
    serials: Dict[str, List[str]] = {}
    for d in devices:
        if d.get("product_type") in NEIGHBOR_KINDS:
            serials.setdefault(d.get("network_id"), []).append(d["serial"])
    has_devices = {d.get("network_id") for d in devices}
    jobs = []
    for net in networks:
        for part in parts:
            if not _wants(part, net):
                continue
            if part == "topology" and net["id"] not in has_devices:
                continue
            if part == "neighbors":
                if not serials.get(net["id"]):
                    continue
                jobs.append((net, part, (serials[net["id"]],)))
            else:
                jobs.append((net, part, ()))
    return jobs


def read_part(ingestor: Any, job: tuple) -> tuple:
    """Run one planned read: (network, part, value or None, error or None)."""
    net, part, extra = job
    try:
        return net, part, getattr(ingestor, PART_GETTERS[part])(net["id"], *extra), None
    except MerakiError as e:
        return net, part, None, e.short


def count_reads(jobs: List[tuple]) -> int:
    """API calls a plan costs: a neighbours job is one per device."""
    return sum(len(extra[0]) if part == "neighbors" else 1 for _, part, extra in jobs)


PART_GETTERS = {
    "vlans": "get_vlans",
    "site_to_site": "get_site_to_site",
    "static_routes": "get_static_routes",
    "firewall": "get_firewall",
    "topology": "get_topology",
    "neighbors": "get_neighbors",
}


def scan_organization(
    ingestor: Any,
    org: Dict[str, Any],
    parts: Iterable[str] = WEB_PARTS,
    network_ids: Optional[Iterable[str]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Everything about one organization the caller asked for.

    The org-wide calls always run: networks and devices are the skeleton, and
    uplinks, VPN status and third-party peers are one call each. Per-network
    parts run only for ``network_ids`` (all when None) and only where the
    network has the product they describe — no VLAN call to a wireless-only
    network. A part that fails for one network is recorded in ``warnings``
    and the rest carry on; failing the org-wide skeleton fails the org.
    """
    org_id = org["id"]
    parts = list(parts)
    warnings: List[str] = []

    def optional(label: str, fn: Callable[[], Any], empty: Any) -> Any:
        try:
            return fn()
        except MerakiError as e:
            warnings.append(f"{label}: {e.short}")
            return empty

    networks = ingestor.get_networks(org_id)
    devices = ingestor.get_devices(org_id)
    uplinks = optional("uplink statuses", lambda: ingestor.get_uplinks(org_id), [])
    vpn_statuses = optional("VPN statuses", lambda: ingestor.get_vpn_statuses(org_id), [])
    third_party = optional("third-party VPN peers", lambda: ingestor.get_third_party_peers(org_id), [])

    wanted = set(network_ids) if network_ids is not None else None
    chosen = [n for n in networks if wanted is None or n["id"] in wanted]
    jobs = plan_parts(chosen, devices, parts)
    if progress and jobs:
        reads = count_reads(jobs)
        progress(f"{org['name']}: {reads} read{'' if reads == 1 else 's'} "
                 f"across {len(chosen)} network{'' if len(chosen) == 1 else 's'}")

    per_network: Dict[str, Dict[str, Any]] = {n["id"]: {} for n in chosen}

    with ThreadPoolExecutor(max_workers=6) as pool:
        for net, part, value, error in pool.map(lambda job: read_part(ingestor, job), jobs):
            if error:
                warnings.append(f"{net['name']} {part.replace('_', ' ')}: {error}")
            else:
                per_network[net["id"]][part] = value
                for e in (value.get("errors") or []) if part == "neighbors" else []:
                    warnings.append(f"{net['name']} neighbours of {e}")

    return {
        "organization_id": org_id,
        "organization_name": org["name"],
        "networks": chosen,
        "all_network_names": {n["id"]: n["name"] for n in networks},
        # Names for every device in the org: a link from a chosen network can
        # land on a device in one that wasn't chosen.
        "all_device_names": {d["serial"]: d.get("name") or d["serial"] for d in devices},
        "all_device_macs": {norm_mac(d.get("mac")): d["serial"] for d in devices if norm_mac(d.get("mac"))},
        "devices": [d for d in devices if wanted is None or d["network_id"] in wanted],
        "uplinks": [u for u in uplinks if wanted is None or u["network_id"] in wanted],
        "vpn_statuses": vpn_statuses,
        "third_party_peers": third_party,
        "per_network": per_network,
        "parts": parts,
        "warnings": warnings,
    }


# ------------------------------------------------------------- analysis ---

def vpn_subnets(scan: Dict[str, Any], network_id: str) -> List[str]:
    """The subnets a network puts into AutoVPN.

    The site-to-site config says which local subnets are in VPN; when it
    wasn't read, the VPN status's exported subnets say the same thing as seen
    by the Dashboard. A network not in AutoVPN exports nothing.
    """
    parts = scan.get("per_network", {}).get(network_id, {})
    s2s = parts.get("site_to_site")
    if s2s is not None:
        if s2s.get("mode", "none") == "none":
            return []
        return [s["subnet"] for s in s2s.get("subnets", []) if s.get("use_vpn") and s.get("subnet")]
    for status in scan.get("vpn_statuses", []):
        if status.get("network_id") == network_id:
            return list(status.get("exported_subnets") or [])
    return []


def find_vpn_overlaps(scan: Dict[str, Any]) -> Dict[str, List[Dict[str, str]]]:
    """Subnets two networks both put into AutoVPN, by network ID.

    AutoVPN can route only one of two overlapping subnets; the other site's
    hosts become unreachable over VPN. This is the copy-pasted branch config
    worth catching. Only networks in one organization can share AutoVPN, so
    overlaps are checked within a scan, never across organizations.
    """
    import ipaddress

    entries = []
    for net in scan.get("networks", []):
        for subnet in vpn_subnets(scan, net["id"]):
            try:
                entries.append((net, subnet, ipaddress.ip_network(subnet, strict=False)))
            except ValueError:
                continue
    overlaps: Dict[str, List[Dict[str, str]]] = {}
    for i, (net_a, text_a, a) in enumerate(entries):
        for net_b, text_b, b in entries[i + 1:]:
            if net_a["id"] == net_b["id"] or a.version != b.version or not a.overlaps(b):
                continue
            overlaps.setdefault(net_a["id"], []).append(
                {"subnet": text_a, "network": net_b["name"], "network_id": net_b["id"], "other": text_b})
            overlaps.setdefault(net_b["id"], []).append(
                {"subnet": text_b, "network": net_a["name"], "network_id": net_a["id"], "other": text_a})
    return overlaps
