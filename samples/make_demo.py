"""Write samples/demo-snapshot.yaml: a fictional estate to try the app on.

    python samples/make_demo.py

Two organizations, with problems planted to show what the app catches:

Example Retail
  HQ             hub, MX250 HA pair, core + access switches, APs, a camera,
                 a PBX and a legacy firewall seen over LLDP/CDP
  Datacenter     hub, static routes (one disabled), IPsec to AWS (up) and
                 Azure (down)
  Branch Chicago spoke to both hubs
  Branch Austin  spoke; WAN1 failed, running on cellular; its data VLAN
                 10.30.1.0/24 overlaps Chicago's            <- overlap
                 (the Datacenter lists it as a peer; Austin doesn't list
                 the Datacenter back)                         <- one-sided
  Branch Denver  spoke; appliance offline, tunnel unreachable <- down
  Branch St Louis spoke with no hubs configured; VLANs off   <- no hubs
  Warehouse      no appliance; 40 APs (collapses at the default limit),
                 uplinked to the HQ core from another network
  Per-port LLDP/CDP finds gear the link-layer topology doesn't show: a
  Catalyst distribution switch at HQ, two Nexus switches in the Datacenter,
  an HP switch behind St Louis's appliance; and IP phones (listed, not drawn)
  HQ also still lists "Branch Retired", a network the scan can't see
                                                              <- not scanned
Example Labs
  Lab Core       hub
  Teleworker 01  Z4 spoke

All addresses are from documentation ranges or RFC 1918; serials are made up.
"""

import os
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

from snapshot import SNAPSHOT_FORMAT, SNAPSHOT_KEY, yaml_lines  # noqa: E402
from version import __version__  # noqa: E402

TAKEN = "2026-11-30T15:00:00Z"


def net(nid, name, types, tags=(), tz="America/Chicago"):
    return {"id": nid, "name": name, "product_types": sorted(types), "tags": sorted(tags),
            "time_zone": tz, "notes": "", "is_bound_to_template": False}


def dev(serial, name, model, kind, nid, lan_ip=None, status="online", public_ip=None,
        wan1=None, wan2=None, tags=(), firmware=None):
    fw = firmware or {"appliance": "MX 18.211.2", "switch": "MS 17.1.2", "wireless": "MR 31.1.5",
                      "camera": "MV 6.2", "cellularGateway": "MG 3.1"}.get(kind, "")
    return {"serial": serial, "name": name, "model": model, "product_type": kind, "network_id": nid,
            "mac": "e0:55:3d:" + ":".join(f"{(zlib.crc32(serial.encode()) >> (8 * i)) & 0xff:02x}" for i in range(3)),
            "lan_ip": lan_ip, "firmware": fw, "tags": sorted(tags), "address": "",
            "status": status, "public_ip": public_ip, "wan1_ip": wan1, "wan2_ip": wan2,
            "gateway": None, "last_reported_at": TAKEN if status != "offline" else "2026-11-28T03:12:44Z"}


def uplink(nid, serial, model, links, ha_role=None):
    return {"network_id": nid, "serial": serial, "model": model, "ha_enabled": ha_role is not None,
            "ha_role": ha_role, "uplinks": [
                {"interface": i, "status": s, "ip": ip, "gateway": gw, "public_ip": pub,
                 "dns": ["8.8.8.8"] if ip else [], "assigned_by": "static" if ip else None}
                for i, s, ip, gw, pub in links]}


def vlan(vid, name, subnet, ip):
    return {"id": vid, "name": name, "subnet": subnet, "appliance_ip": ip,
            "dhcp": "Run a DHCP server", "group_policy_id": None}


def s2s(mode, hubs=(), subnets=()):
    return {"mode": mode, "hubs": [{"hub_id": h, "default_route": False} for h in hubs],
            "subnets": [{"subnet": s, "use_vpn": v} for s, v in subnets]}


def status(nid, name, serial, mode, exported, peers, third=(), device_status="online"):
    return {"network_id": nid, "network_name": name, "serial": serial, "device_status": device_status,
            "mode": mode, "exported_subnets": list(exported),
            "meraki_peers": [{"network_id": p, "network_name": n, "reachability": r} for p, n, r in peers],
            "third_party_peers": [{"name": n, "public_ip": ip, "reachability": r} for n, ip, r in third]}


def rule(policy, proto, src, dst, dport="Any", comment="", sport="Any"):
    return {"policy": policy, "protocol": proto, "src": src.split(","), "src_port": [sport],
            "dst": dst.split(","), "dst_port": dport.split(","), "comment": comment, "syslog": False}


def rules(*items):
    out = [dict(r, index=i, default=False) for i, r in enumerate(items, 1)]
    out.append({"index": len(out) + 1, "policy": "allow", "protocol": "any", "src": ["Any"],
                "src_port": ["Any"], "dst": ["Any"], "dst_port": ["Any"],
                "comment": "Default rule", "default": True, "syslog": False})
    return out


def topo(nodes, links):
    """nodes: {key: serial or (name, platform, mgmt_ip)}; links: (keyA, portA, keyB, portB, proto)."""
    out_nodes = {}
    for key, value in nodes.items():
        if isinstance(value, str):
            out_nodes[key] = {"serial": value, "name": None}
        else:
            name, platform, ip = value
            out_nodes[key] = {"serial": None, "name": name, "platform": platform, "mgmt_ip": ip, "mac": None}
    return {"nodes": out_nodes, "errors": [], "links": [
        {"a": {"node": a, "serial": out_nodes[a]["serial"], "port": pa},
         "b": {"node": b, "serial": out_nodes[b]["serial"], "port": pb}, "protocol": proto}
        for a, pa, b, pb, proto in links]}


def neighbors(reports):
    """reports: {serial: [(port, remote serial, remote port) or (port, dict)]}.

    A Meraki peer is described the way a Meraki device advertises itself;
    anything else gives its own fields. Built after every device exists, so
    a MAC can be looked up.
    """
    def entry(port, other, remote_port=None):
        if isinstance(other, str):
            d = DEVICES[other]
            caps = {"wireless": "WLAN access point", "appliance": "Router",
                    "camera": "Station only"}.get(d["product_type"], "Bridge")
            return {"port": port, "protocol": "lldp", "name": f"Meraki {d['model']} - {d['name']}",
                    "remote_port": remote_port, "port_description": "", "platform": "",
                    "description": f"Meraki {d['model']} Cloud Managed", "version": "",
                    "mgmt_ip": d["lan_ip"] or "", "mac": d["mac"].replace(":", ""),
                    "native_vlan": 99, "capabilities": caps}
        out = {"port": port, "protocol": "lldp", "name": "", "remote_port": "", "port_description": "",
               "platform": "", "description": "", "version": "", "mgmt_ip": "", "mac": None,
               "native_vlan": None, "capabilities": ""}
        out.update(other)
        return out
    return {"by_device": {serial: [entry(*r) for r in rows] for serial, rows in reports.items()},
            "errors": []}


def phone(n, vlan=10):
    return {"protocol": "lldp+cdp", "name": f"SEP00562B0{n:05X}", "remote_port": "Port 1",
            "platform": "Cisco IP Phone 8845", "version": "sip8845_65.14-2-1",
            "mgmt_ip": f"10.10.20.{100 + n}", "native_vlan": vlan, "capabilities": "Bridge, Telephone"}


# ------------------------------------------------------------ Example Retail

HQ, DC, CHI, AUS, DEN, STL, WH, OLD = (
    "L_646829496481100001", "L_646829496481100002", "L_646829496481100003",
    "L_646829496481100004", "L_646829496481100005", "L_646829496481100006",
    "L_646829496481100007", "L_646829496481100099")

retail_networks = [
    net(HQ, "HQ", ["appliance", "switch", "wireless", "camera"], ["hq"]),
    net(DC, "Datacenter", ["appliance", "switch"], ["dc"]),
    net(CHI, "Branch Chicago", ["appliance", "switch", "wireless"], ["branch"]),
    net(AUS, "Branch Austin", ["appliance", "wireless"], ["branch"], "America/Chicago"),
    net(DEN, "Branch Denver", ["appliance", "switch"], ["branch"], "America/Denver"),
    net(STL, "Branch St Louis", ["appliance"], ["branch"]),
    net(WH, "Warehouse", ["switch", "wireless"], ["warehouse"]),
]

retail_devices = [
    dev("Q2HQ-MX01-0001", "hq-mx-01", "MX250", "appliance", HQ, "10.10.99.1", public_ip="203.0.113.10",
        wan1="203.0.113.10", wan2="198.51.100.20"),
    dev("Q2HQ-MX02-0002", "hq-mx-02", "MX250", "appliance", HQ, "10.10.99.2", public_ip="203.0.113.11",
        wan1="203.0.113.11"),
    dev("Q2HQ-CORE-0001", "hq-core-01", "MS390-48UX", "switch", HQ, "10.10.99.10"),
    dev("Q2HQ-ACC1-0001", "hq-access-01", "MS120-48LP", "switch", HQ, "10.10.99.11"),
    dev("Q2HQ-ACC2-0002", "hq-access-02", "MS120-48LP", "switch", HQ, "10.10.99.12", status="alerting"),
    *[dev(f"Q2HQ-AP0{i}-000{i}", f"hq-ap-0{i}", "MR46", "wireless", HQ, f"10.10.99.{20 + i}") for i in range(1, 5)],
    dev("Q2HQ-CAM1-0001", "hq-lobby-cam", "MV72", "camera", HQ, "10.10.99.40"),

    dev("Q2DC-MX01-0001", "dc-mx-01", "MX450", "appliance", DC, "10.20.0.1", public_ip="203.0.113.50",
        wan1="203.0.113.50", wan2="203.0.113.51"),
    dev("Q2DC-SW01-0001", "dc-sw-01", "MS425-32", "switch", DC, "10.20.0.10"),
    dev("Q2DC-SW02-0002", "dc-sw-02", "MS425-32", "switch", DC, "10.20.0.11"),

    dev("Q2CH-MX01-0001", "chi-mx", "MX68W", "appliance", CHI, "10.30.1.1", public_ip="192.0.2.30", wan1="192.0.2.30"),
    dev("Q2CH-SW01-0001", "chi-sw", "MS120-8LP", "switch", CHI, "10.30.1.2"),
    dev("Q2CH-AP01-0001", "chi-ap-01", "MR36", "wireless", CHI, "10.30.1.11"),
    dev("Q2CH-AP02-0002", "chi-ap-02", "MR36", "wireless", CHI, "10.30.1.12"),

    dev("Q2AU-MX01-0001", "aus-mx", "MX67C", "appliance", AUS, "10.30.1.1", public_ip="100.64.12.7"),
    dev("Q2AU-AP01-0001", "aus-ap-01", "MR36", "wireless", AUS, "10.30.1.11"),

    dev("Q2DE-MX01-0001", "den-mx", "MX68", "appliance", DEN, "10.40.1.1", status="offline"),
    dev("Q2DE-SW01-0001", "den-sw", "MS120-8", "switch", DEN, "10.40.1.2", status="offline"),

    dev("Q2SL-MX01-0001", "stl-mx", "MX67", "appliance", STL, "10.50.0.1", public_ip="192.0.2.80", wan1="192.0.2.80"),

    dev("Q2WH-SW01-0001", "wh-sw-01", "MS250-48FP", "switch", WH, "10.10.99.60"),
    *[dev(f"Q2WH-A{i:03d}-{i:04d}", f"wh-ap-{i:02d}", "MR57" if i % 4 else "MR86", "wireless", WH,
          f"10.10.98.{i}", status="offline" if i in (17, 33) else "online") for i in range(1, 41)],
]

retail_uplinks = [
    uplink(HQ, "Q2HQ-MX01-0001", "MX250", [
        ("wan1", "active", "203.0.113.10", "203.0.113.1", "203.0.113.10"),
        ("wan2", "ready", "198.51.100.20", "198.51.100.1", "198.51.100.20")], ha_role="primary"),
    uplink(HQ, "Q2HQ-MX02-0002", "MX250", [
        ("wan1", "ready", "203.0.113.11", "203.0.113.1", "203.0.113.11"),
        ("wan2", "not connected", None, None, None)], ha_role="spare"),
    uplink(DC, "Q2DC-MX01-0001", "MX450", [
        ("wan1", "active", "203.0.113.50", "203.0.113.49", "203.0.113.50"),
        ("wan2", "active", "203.0.113.51", "203.0.113.49", "203.0.113.51")]),
    uplink(CHI, "Q2CH-MX01-0001", "MX68W", [
        ("wan1", "active", "192.0.2.30", "192.0.2.1", "192.0.2.30"),
        ("wan2", "not connected", None, None, None)]),
    uplink(AUS, "Q2AU-MX01-0001", "MX67C", [
        ("wan1", "failed", "192.0.2.66", "192.0.2.65", None),
        ("cellular", "active", "100.64.12.7", "100.64.12.1", "100.64.12.7")]),
    uplink(DEN, "Q2DE-MX01-0001", "MX68", [
        ("wan1", "failed", None, None, None),
        ("wan2", "not connected", None, None, None)]),
    uplink(STL, "Q2SL-MX01-0001", "MX67", [
        ("wan1", "active", "192.0.2.80", "192.0.2.65", "192.0.2.80")]),
]

HQ_SUBNETS = ["10.10.10.0/24", "10.10.20.0/24", "10.10.99.0/24"]
DC_SUBNETS = ["10.20.0.0/22", "10.20.4.0/24", "172.16.0.0/16"]

retail_vpn = [
    status(HQ, "HQ", "Q2HQ-MX01-0001", "hub", HQ_SUBNETS, [
        (DC, "Datacenter", "reachable"), (CHI, "Branch Chicago", "reachable"),
        (AUS, "Branch Austin", "reachable"), (DEN, "Branch Denver", "unreachable"),
        (OLD, "Branch Retired", "unreachable")]),
    status(DC, "Datacenter", "Q2DC-MX01-0001", "hub", DC_SUBNETS, [
        (HQ, "HQ", "reachable"), (CHI, "Branch Chicago", "reachable"),
        (AUS, "Branch Austin", "reachable")],
        third=[("AWS-VGW", "198.51.100.200", "reachable"), ("Azure-VNG", "198.51.100.210", "unreachable")]),
    status(CHI, "Branch Chicago", "Q2CH-MX01-0001", "spoke", ["10.30.1.0/24", "10.30.2.0/24"], [
        (HQ, "HQ", "reachable"), (DC, "Datacenter", "reachable")]),
    status(AUS, "Branch Austin", "Q2AU-MX01-0001", "spoke", ["10.30.1.0/24"], [
        (HQ, "HQ", "reachable")]),
    status(DEN, "Branch Denver", "Q2DE-MX01-0001", "spoke", ["10.40.1.0/24"], [
        (HQ, "HQ", "unreachable")], device_status="offline"),
    status(STL, "Branch St Louis", "Q2SL-MX01-0001", "spoke", ["10.50.0.0/24"], []),
]

retail_third_party = [
    {"name": "AWS-VGW", "public_ip": "198.51.100.200", "remote_id": None, "local_id": None,
     "private_subnets": ["10.100.0.0/16"], "ike_version": "2", "ipsec_policies_preset": "aws",
     "ipsec_policies": {}, "network_tags": ["dc"]},
    {"name": "Azure-VNG", "public_ip": "198.51.100.210", "remote_id": None, "local_id": None,
     "private_subnets": ["10.200.0.0/16", "10.201.0.0/16", "10.202.0.0/16"], "ike_version": "2",
     "ipsec_policies_preset": "azure", "ipsec_policies": {}, "network_tags": ["dc"]},
    {"name": "Partner-SFTP", "public_ip": "192.0.2.250", "remote_id": None, "local_id": None,
     "private_subnets": ["192.168.77.0/24"], "ike_version": "1", "ipsec_policies_preset": "default",
     "ipsec_policies": {}, "network_tags": ["none"]},
]

branch_rules = rules(
    rule("deny", "any", "VLAN(30).*", "10.0.0.0/8", comment="Guest can't reach internal"),
    rule("allow", "tcp", "Any", "10.20.0.0/22", "443,8443", "Apps in the DC"),
)

retail_per_network = {
    HQ: {
        "vlans": {"vlans_enabled": True, "vlans": [
            vlan(10, "Data", "10.10.10.0/24", "10.10.10.1"), vlan(20, "Voice", "10.10.20.0/24", "10.10.20.1"),
            vlan(30, "Guest", "10.10.30.0/24", "10.10.30.1"), vlan(99, "Mgmt", "10.10.99.0/24", "10.10.99.1")]},
        "site_to_site": s2s("hub", subnets=[(s, True) for s in HQ_SUBNETS] + [("10.10.30.0/24", False)]),
        "static_routes": [],
        "firewall": rules(
            rule("deny", "any", "10.10.30.0/24", "10.0.0.0/8", comment="Guest isolation"),
            rule("allow", "tcp", "10.10.10.0/24", "10.20.0.0/22", "22,3389", "Admin to DC"),
            rule("deny", "tcp", "Any", "Any", "23", "No telnet anywhere"),
        ),
        "topology": topo({
            "1": "Q2HQ-MX01-0001", "2": "Q2HQ-MX02-0002", "3": "Q2HQ-CORE-0001",
            "4": "Q2HQ-ACC1-0001", "5": "Q2HQ-ACC2-0002",
            "6": "Q2HQ-AP01-0001", "7": "Q2HQ-AP02-0002", "8": "Q2HQ-AP03-0003", "9": "Q2HQ-AP04-0004",
            "10": "Q2HQ-CAM1-0001",
            "11": ("pbx-01", "Linux 5.15 Asterisk", "10.10.20.5"),
            "12": ("legacy-asa", "Cisco ASA5516", "10.10.99.250"),
        }, [
            ("1", "3", "3", "1", "lldp"), ("2", "3", "3", "2", "lldp"),
            ("3", "47", "4", "49", "lldp"), ("3", "48", "5", "49", "lldp"),
            ("4", "1", "6", "0", "lldp"), ("4", "2", "7", "0", "lldp"),
            ("5", "1", "8", "0", "lldp"), ("5", "2", "9", "0", "lldp"),
            ("5", "10", "10", "0", "lldp"),
            ("3", "24", "11", "eth0", "lldp"), ("3", "23", "12", "Gi1/1", "cdp"),
        ]),
    },
    DC: {
        "vlans": {"vlans_enabled": True, "vlans": [
            vlan(100, "Servers", "10.20.0.0/22", "10.20.0.1"), vlan(110, "Storage", "10.20.4.0/24", "10.20.4.1")]},
        "site_to_site": s2s("hub", subnets=[("10.20.0.0/22", True), ("10.20.4.0/24", True),
                                            ("172.16.0.0/16", True), ("192.168.200.0/24", False)]),
        "static_routes": [
            {"name": "Legacy MPLS", "subnet": "172.16.0.0/16", "gateway_ip": "10.20.0.254",
             "gateway_vlan_id": 100, "enabled": True},
            {"name": "Old lab", "subnet": "192.168.200.0/24", "gateway_ip": "10.20.0.253",
             "gateway_vlan_id": 100, "enabled": False},
        ],
        "firewall": rules(rule("allow", "any", "Any", "Any", comment="DC egress open")),
        "topology": topo({"1": "Q2DC-MX01-0001", "2": "Q2DC-SW01-0001", "3": "Q2DC-SW02-0002"}, [
            ("1", "5", "2", "31", "lldp"), ("1", "6", "3", "31", "lldp"), ("2", "32", "3", "32", "lldp")]),
    },
    CHI: {
        "vlans": {"vlans_enabled": True, "vlans": [
            vlan(10, "Data", "10.30.1.0/24", "10.30.1.1"), vlan(20, "Voice", "10.30.2.0/24", "10.30.2.1")]},
        "site_to_site": s2s("spoke", [HQ, DC], [("10.30.1.0/24", True), ("10.30.2.0/24", True)]),
        "static_routes": [],
        "firewall": branch_rules,
        "topology": topo({"1": "Q2CH-MX01-0001", "2": "Q2CH-SW01-0001", "3": "Q2CH-AP01-0001",
                          "4": "Q2CH-AP02-0002"}, [
            ("1", "3", "2", "8", "lldp"), ("2", "1", "3", "0", "lldp"), ("2", "2", "4", "0", "lldp")]),
    },
    AUS: {
        "vlans": {"vlans_enabled": True, "vlans": [vlan(1, "Data", "10.30.1.0/24", "10.30.1.1")]},
        "site_to_site": s2s("spoke", [HQ], [("10.30.1.0/24", True)]),
        "static_routes": [],
        "firewall": branch_rules,
        "topology": topo({"1": "Q2AU-MX01-0001", "2": "Q2AU-AP01-0001"}, [("1", "4", "2", "0", "lldp")]),
    },
    DEN: {
        "vlans": {"vlans_enabled": True, "vlans": [vlan(10, "Data", "10.40.1.0/24", "10.40.1.1")]},
        "site_to_site": s2s("spoke", [HQ], [("10.40.1.0/24", True)]),
        "static_routes": [],
        "firewall": branch_rules,
        "topology": topo({"1": "Q2DE-MX01-0001", "2": "Q2DE-SW01-0001"}, [("1", "3", "2", "8", "lldp")]),
    },
    STL: {
        "vlans": {"vlans_enabled": False, "vlans": [
            {"id": None, "name": "Single LAN", "subnet": "10.50.0.0/24", "appliance_ip": "10.50.0.1",
             "dhcp": None, "group_policy_id": None}]},
        "site_to_site": s2s("spoke", [], [("10.50.0.0/24", True)]),
        "static_routes": [],
        "firewall": rules(),
        "topology": topo({"1": "Q2SL-MX01-0001"}, []),
    },
    WH: {
        # The warehouse switch uplinks to the HQ core, which lives in another
        # network: the link is drawn between networks.
        "topology": topo(
            {"1": "Q2WH-SW01-0001", "99": "Q2HQ-CORE-0001",
             **{str(100 + i): f"Q2WH-A{i:03d}-{i:04d}" for i in range(1, 41)}},
            [("1", "52", "99", "40", "lldp")] +
            [("1", str(i), str(100 + i), "0", "lldp") for i in range(1, 41)]),
    },
}

# -------------------------------------------------------------- Example Labs

LAB, TW1 = "L_575525651841200001", "L_575525651841200002"

labs = {
    "id": "200002", "name": "Example Labs", "api_enabled": True, "licensing": "co-term", "region": "North America",
    "networks": [net(LAB, "Lab Core", ["appliance", "switch"], ["lab"]),
                 net(TW1, "Teleworker 01", ["appliance"], ["teleworker"], "America/New_York")],
    "devices": [
        dev("Q2LB-MX01-0001", "lab-mx", "MX85", "appliance", LAB, "172.20.0.1", public_ip="198.51.100.90",
            wan1="198.51.100.90"),
        dev("Q2LB-SW01-0001", "lab-sw", "MS130-24P", "switch", LAB, "172.20.0.2"),
        dev("Q2TW-Z401-0001", "tw01-z4", "Z4", "appliance", TW1, "172.20.10.1", public_ip="100.64.90.4"),
    ],
    "uplinks": [
        uplink(LAB, "Q2LB-MX01-0001", "MX85", [("wan1", "active", "198.51.100.90", "198.51.100.89", "198.51.100.90")]),
        uplink(TW1, "Q2TW-Z401-0001", "Z4", [("wan1", "active", "192.168.1.50", "192.168.1.1", "100.64.90.4")]),
    ],
    "vpn_statuses": [
        status(LAB, "Lab Core", "Q2LB-MX01-0001", "hub", ["172.20.0.0/24"], [(TW1, "Teleworker 01", "reachable")]),
        status(TW1, "Teleworker 01", "Q2TW-Z401-0001", "spoke", ["172.20.10.0/24"], [(LAB, "Lab Core", "reachable")]),
    ],
    "third_party_peers": [],
    "per_network": {
        LAB: {
            "vlans": {"vlans_enabled": True, "vlans": [vlan(1, "Lab", "172.20.0.0/24", "172.20.0.1")]},
            "site_to_site": s2s("hub", subnets=[("172.20.0.0/24", True)]),
            "static_routes": [], "firewall": rules(),
            "topology": topo({"1": "Q2LB-MX01-0001", "2": "Q2LB-SW01-0001"}, [("1", "3", "2", "24", "lldp")]),
        },
        TW1: {
            "vlans": {"vlans_enabled": True, "vlans": [vlan(1, "Home", "172.20.10.0/24", "172.20.10.1")]},
            "site_to_site": s2s("spoke", [LAB], [("172.20.10.0/24", True)]),
            "static_routes": [], "firewall": rules(),
            "topology": topo({"1": "Q2TW-Z401-0001"}, []),
        },
    },
    "warnings": [],
}

retail = {
    "id": "100001", "name": "Example Retail", "api_enabled": True, "licensing": "per-device",
    "region": "North America",
    "networks": retail_networks, "devices": retail_devices, "uplinks": retail_uplinks,
    "vpn_statuses": retail_vpn, "third_party_peers": retail_third_party,
    "per_network": retail_per_network, "warnings": [],
}

# ------------------------------------------------------ per-port neighbours

DEVICES = {d["serial"]: d for d in retail_devices + labs["devices"]}

retail_per_network[HQ]["neighbors"] = neighbors({
    "Q2HQ-MX01-0001": [("3", "Q2HQ-CORE-0001", "1")],
    "Q2HQ-MX02-0002": [("3", "Q2HQ-CORE-0001", "2")],
    "Q2HQ-CORE-0001": [
        ("1", "Q2HQ-MX01-0001", "3"), ("2", "Q2HQ-MX02-0002", "3"),
        ("23", {"protocol": "cdp", "name": "legacy-asa", "remote_port": "GigabitEthernet1/1",
                "platform": "Cisco ASA5516", "version": "9.8(4)", "mgmt_ip": "10.10.99.250",
                "capabilities": "Router"}),
        ("24", {"name": "pbx-01", "remote_port": "eth0", "description": "Linux 5.15 Asterisk",
                "platform": "Linux 5.15 Asterisk", "mgmt_ip": "10.10.20.5", "capabilities": "Other",
                "native_vlan": 20}),
        ("40", "Q2WH-SW01-0001", "52"),
        # Not in the link-layer topology: found only on the core's own ports.
        *[(p, {"protocol": "lldp+cdp", "name": "hq-dist-c9300", "remote_port": f"TenGigabitEthernet1/1/{i}",
               "platform": "cisco C9300-48P", "version": "17.9.4a", "mgmt_ip": "10.10.99.5",
               "mac": "a0f8491c2d00", "native_vlan": 99, "capabilities": "Router, Bridge",
               "description": "Cisco IOS XE Software, Version 17.09.04a"})
          for i, p in ((1, "45"), (2, "46"))],
        ("47", "Q2HQ-ACC1-0001", "49"), ("48", "Q2HQ-ACC2-0002", "49"),
    ],
    "Q2HQ-ACC1-0001": [("1", "Q2HQ-AP01-0001", "port0"), ("2", "Q2HQ-AP02-0002", "port0"),
                       *[(str(p), phone(p)) for p in (5, 6, 7)], ("49", "Q2HQ-CORE-0001", "47")],
    "Q2HQ-ACC2-0002": [("1", "Q2HQ-AP03-0003", "port0"), ("2", "Q2HQ-AP04-0004", "port0"),
                       ("10", "Q2HQ-CAM1-0001", "port0"), ("12", phone(12)), ("49", "Q2HQ-CORE-0001", "48")],
    **{f"Q2HQ-AP0{i}-000{i}": [("wired0", "Q2HQ-ACC1-0001" if i < 3 else "Q2HQ-ACC2-0002", f"Port {2 - i % 2}")]
       for i in range(1, 5)},
})
retail_per_network[DC]["neighbors"] = neighbors({
    "Q2DC-MX01-0001": [("5", "Q2DC-SW01-0001", "31"), ("6", "Q2DC-SW02-0002", "31")],
    **{f"Q2DC-SW0{i}-000{i}": [
        ("31", "Q2DC-MX01-0001", str(4 + i)), ("32", f"Q2DC-SW0{3 - i}-000{3 - i}", "32"),
        ("48", {"protocol": "lldp+cdp", "name": f"dc-n9k-0{i}", "remote_port": "Ethernet1/49",
                "platform": "N9K-C93180YC-FX", "version": "10.3(4a)", "mgmt_ip": f"10.20.0.{1 + i}",
                "mac": f"00a742bb0{i}00", "native_vlan": 100, "capabilities": "Router, Bridge",
                "description": "Cisco Nexus Operating System (NX-OS) Software 10.3(4a)"}),
    ] for i in (1, 2)},
})
retail_per_network[CHI]["neighbors"] = neighbors({
    "Q2CH-MX01-0001": [("3", "Q2CH-SW01-0001", "8")],
    "Q2CH-SW01-0001": [("1", "Q2CH-AP01-0001", "port0"), ("2", "Q2CH-AP02-0002", "port0"),
                       ("5", phone(31, 20)), ("8", "Q2CH-MX01-0001", "3")],
    "Q2CH-AP01-0001": [("wired0", "Q2CH-SW01-0001", "Port 1")],
    "Q2CH-AP02-0002": [("wired0", "Q2CH-SW01-0001", "Port 2")],
})
retail_per_network[AUS]["neighbors"] = neighbors({
    "Q2AU-MX01-0001": [("4", "Q2AU-AP01-0001", "port0")],
    "Q2AU-AP01-0001": [("wired0", "Q2AU-MX01-0001", "Port 4")],
})
retail_per_network[DEN]["neighbors"] = neighbors({
    "Q2DE-MX01-0001": [("3", "Q2DE-SW01-0001", "8")],
    "Q2DE-SW01-0001": [("8", "Q2DE-MX01-0001", "3")],
})
retail_per_network[STL]["neighbors"] = neighbors({
    # No Meraki switch here; the appliance hears an HP switch on its LAN.
    "Q2SL-MX01-0001": [("3", {"name": "stl-closet-sw", "remote_port": "24", "platform": "HP J9773A 2530-24G-PoEP",
                              "description": "HP J9773A 2530-24G-PoEP Switch, revision YA.16.10",
                              "mgmt_ip": "10.50.0.2", "mac": "9457a5100c00", "capabilities": "Bridge"})],
})
retail_per_network[WH]["neighbors"] = neighbors({
    "Q2WH-SW01-0001": [(str(i), f"Q2WH-A{i:03d}-{i:04d}", "port0") for i in range(1, 41)] +
                      [("52", "Q2HQ-CORE-0001", "40")],
    **{f"Q2WH-A{i:03d}-{i:04d}": [("wired0", "Q2WH-SW01-0001", f"Port {i}")]
       for i in range(1, 41) if i not in (17, 33)},
})
labs["per_network"][LAB]["neighbors"] = neighbors({
    "Q2LB-MX01-0001": [("3", "Q2LB-SW01-0001", "24")],
    "Q2LB-SW01-0001": [("24", "Q2LB-MX01-0001", "3")],
})
labs["per_network"][TW1]["neighbors"] = neighbors({"Q2TW-Z401-0001": []})

snapshot = {
    SNAPSHOT_KEY: SNAPSHOT_FORMAT,
    "taken": TAKEN,
    "merakimap_version": __version__,
    "organizations": [retail, labs],
}

if __name__ == "__main__":
    path = os.path.join(HERE, "demo-snapshot.yaml")
    header = [
        "# merakimap demo snapshot: a fictional estate, generated by samples/make_demo.py.",
        "#   python app/merakimap.py vpn --file samples/demo-snapshot.yaml --problems",
        "#   MERAKI_SNAPSHOT=samples/demo-snapshot.yaml python app/app.py",
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write("\n".join(header + yaml_lines(snapshot)) + "\n")
    print(f"Wrote {path}")
