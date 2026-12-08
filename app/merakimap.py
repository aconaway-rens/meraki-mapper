"""Command-line queries over the same Meraki objects the app draws.

    python app/merakimap.py orgs
    python app/merakimap.py networks  [--org ORG] [--network NET ...] [filters]
    python app/merakimap.py devices   [--type switch] [--status offline] [--problems]
    python app/merakimap.py vlans     [--subnet 10.30.1.5] [--overlaps]
    python app/merakimap.py uplinks   [--problems]
    python app/merakimap.py vpn       [--peer GLOB] [--third-party] [--problems]
    python app/merakimap.py routes    [--subnet CIDR] [--disabled]
    python app/merakimap.py firewall  [--port 443] [--src IP] [--dst CIDR] [--policy deny]
    python app/merakimap.py neighbors [--device GLOB] [--non-meraki] [--no-endpoints]
    python app/merakimap.py export    [--org '*']      then any command with --file

Reads with the app's own API key (MERAKI_DASHBOARD_API_KEY, or app/.env).

Scope runs in two stages. Organizations first; then networks, picked from the
organization's network list before anything per-network is read — Meraki's
rate limit is per organization, so a firewall query about three branches
shouldn't read four hundred. Leave out --org or --network on a terminal and
the CLI asks, listing the choices.

Firewall filters match L3 rules as written, in order. The first matching rule
is the one Meraki applies; a later allow after an earlier deny never fires.
"""

import argparse
import contextlib
import csv
import fnmatch
import ipaddress
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from meraki_client import MerakiError, NoApiKey  # noqa: E402
from meraki_ingest import (  # noqa: E402
    MerakiIngestor, find_vpn_overlaps, is_endpoint, norm_port, scan_organization, vpn_subnets,
)
from snapshot import SnapshotError, SnapshotIngestor, snapshot_organization, write_snapshot, yaml_dump  # noqa: E402
from version import __version__  # noqa: E402

NOUNS = {
    "networks": "networks", "devices": "devices", "vlans": "VLANs", "uplinks": "uplinks",
    "vpn": "VPN peers", "routes": "static routes", "firewall": "firewall rules",
    "neighbors": "links", "orgs": "organizations",
}

# Per-network reads each command needs; the org-wide reads always happen.
PARTS = {
    "networks": [], "devices": [], "uplinks": [],
    "vlans": ["vlans", "site_to_site"],
    "vpn": ["site_to_site"],
    "routes": ["static_routes", "site_to_site"],
    "firewall": ["firewall"],
    "neighbors": ["topology", "neighbors"],
}
# Commands about the appliance only offer networks that have one.
APPLIANCE_KINDS = {"vlans", "uplinks", "vpn", "routes", "firewall"}

CELL_WIDTH = 40


def note(message: str = "") -> None:
    """Talk to the operator on stderr, so stdout stays clean for pipes."""
    # Flushed first, so a footnote lands under the table it's about even
    # when stdout is buffered.
    sys.stdout.flush()
    print(message, file=sys.stderr)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


_prompted = False


def ask(question: str) -> str:
    global _prompted
    _prompted = True
    return input(question).strip()


def matches_any(value: Optional[str], patterns: Iterable[str]) -> bool:
    if not value:
        return False
    value = str(value).lower()
    return any(fnmatch.fnmatchcase(value, p.lower()) for p in patterns)


def join_list(values: List[Any], cap: Optional[int] = None) -> str:
    values = [str(v) for v in values if v is not None and v != ""]
    text = ",".join(values)
    if cap is None or len(text) <= cap:
        return text
    shown: List[str] = []
    for value in values:
        if len(",".join(shown + [value])) > cap and shown:
            break
        shown.append(value)
    return ",".join(shown) + f" +{len(values) - len(shown)} more"


def print_table(headers: List[str], rows: List[List[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    for row in [headers, ["-" * w for w in widths]] + rows:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


# --------------------------------------------------------- stage 1: orgs ---

def choose_orgs(ingestor: Any, wanted: Optional[List[str]]) -> List[Dict[str, Any]]:
    """The organizations to read. ``'*'`` is every one with API access on."""
    orgs = sorted(ingestor.get_organizations(), key=lambda o: o["name"].lower())
    if not orgs:
        raise SystemExit("This API key sees no organizations.")
    listing = "\n".join(f"  {o['name']}  ({o['id']})" for o in orgs)

    def pick(tokens: List[str]) -> List[Dict[str, Any]]:
        chosen, bad, skipped = [], [], []
        for token in tokens:
            exact = [o for o in orgs if token.lower() in (o["id"].lower(), o["name"].lower())]
            globbed = [o for o in orgs if matches_any(o["name"], [token]) or matches_any(o["id"], [token])]
            found = exact or [o for o in globbed if o["api_enabled"]]
            if not exact:
                skipped += [o["name"] for o in globbed if not o["api_enabled"] and o["name"] not in skipped]
            if not found:
                bad.append(token)
            chosen += [o for o in found if o not in chosen]
        if bad:
            raise ValueError(", ".join(bad))
        if skipped:
            note(f"Skipping organization(s) with API access off: {', '.join(skipped)}")
        return chosen

    if wanted:
        try:
            return pick(wanted)
        except ValueError as e:
            raise SystemExit(f"No organization matches '{e}'. Available:\n{listing}")
    if len(orgs) == 1:
        note(f"Organization: {orgs[0]['name']} (the only one visible)")
        return orgs
    if not interactive():
        raise SystemExit(f"Pass --org (or --org '*' for all); this key sees several:\n{listing}")

    note("Organizations:")
    for i, org in enumerate(orgs, 1):
        note(f"  {i:>3}) {org['name']}  ({org['id']}){'' if org['api_enabled'] else '  [API disabled]'}")
    while True:
        answer = ask("Pick organizations (numbers or names, comma-separated; * for all): ")
        tokens = [orgs[int(t) - 1]["id"] if t.isdigit() and 1 <= int(t) <= len(orgs) else t
                  for t in answer.replace(",", " ").split()]
        if not tokens:
            continue
        try:
            return pick(tokens)
        except ValueError as e:
            note(f"  Not in the list: {e}")


# ----------------------------------------------------- stage 2: networks ---

def choose_networks(
    networks: List[Dict[str, Any]], wanted: Optional[List[str]], kind: str, multi_org: bool,
) -> Optional[List[str]]:
    """Network IDs to read, from the org's list, or None for all of them."""
    offered = [n for n in networks if kind not in APPLIANCE_KINDS or "appliance" in n["product_types"]]
    if wanted:
        if "*" in wanted:
            return None
        chosen = [n["id"] for n in offered
                  if matches_any(n["name"], wanted) or n["id"] in wanted]
        unmatched = [w for w in wanted if not any(matches_any(n["name"], [w]) or n["id"] == w for n in offered)]
        if unmatched:
            note(f"Note: no network with {NOUNS[kind]} matches {', '.join(unmatched)}")
        return chosen
    if len(offered) <= 1 or not interactive():
        return None

    note(f"Networks{' with an appliance' if kind in APPLIANCE_KINDS else ''}:")
    for i, n in enumerate(offered, 1):
        where = f"  [{n['_org']}]" if multi_org else ""
        note(f"  {i:>3}) {n['name']}  ({', '.join(n['product_types'])}){where}")
    while True:
        answer = ask("Pick networks (numbers or names, wildcards ok, comma-separated; Enter for all): ")
        if not answer or answer == "*":
            return None
        picked, bad = [], []
        for token in answer.replace(",", " ").split():
            if token.isdigit() and 1 <= int(token) <= len(offered):
                picked.append(offered[int(token) - 1]["id"])
            else:
                hits = [n["id"] for n in offered if matches_any(n["name"], [token])]
                (picked.extend(hits) if hits else bad.append(token))
        if not bad:
            return list(dict.fromkeys(picked))
        note(f"  Not in the list: {', '.join(bad)}")


# --------------------------------------------------------------- objects ---

def device_names(scan: Dict[str, Any]) -> Dict[str, str]:
    return scan.get("all_device_names") or {d["serial"]: d.get("name") or d["serial"] for d in scan["devices"]}


def build_objects(scan: Dict[str, Any], kind: str) -> List[Dict[str, Any]]:
    """One flat record per row, for the kind asked. Every record names its org and network."""
    org = scan["organization_name"]
    names = {n["id"]: n["name"] for n in scan["networks"]}
    per = scan["per_network"]
    out: List[Dict[str, Any]] = []
    statuses = {s["network_id"]: s for s in scan.get("vpn_statuses", [])}

    if kind == "networks":
        counts: Dict[str, int] = {}
        for d in scan["devices"]:
            counts[d["network_id"]] = counts.get(d["network_id"], 0) + 1
        for n in scan["networks"]:
            out.append({"org": org, "network": n["name"], "id": n["id"], "product_types": n["product_types"],
                        "tags": n["tags"], "devices": counts.get(n["id"], 0),
                        "vpn_mode": (statuses.get(n["id"]) or {}).get("mode") or ("none" if "appliance" in n["product_types"] else ""),
                        "time_zone": n.get("time_zone")})

    elif kind == "devices":
        for d in scan["devices"]:
            out.append({"org": org, "network": names.get(d["network_id"], d["network_id"]), **d})

    elif kind == "vlans":
        analysis = dict(scan, networks=scan.get("all_networks", scan["networks"]))
        overlaps = find_vpn_overlaps(analysis)
        for n in scan["networks"]:
            data = per.get(n["id"], {}).get("vlans")
            if data is None:
                continue
            in_vpn = set(vpn_subnets(scan, n["id"]))
            for v in data["vlans"]:
                hits = [o for o in overlaps.get(n["id"], []) if o["subnet"] == v["subnet"]]
                out.append({"org": org, "network": n["name"], "vlans_enabled": data["vlans_enabled"], **v,
                            "in_vpn": v["subnet"] in in_vpn,
                            "overlaps": [f"{o['network']} {o['other']}" for o in hits]})

    elif kind == "uplinks":
        dev_names = device_names(scan)
        for u in scan["uplinks"]:
            for link in u["uplinks"]:
                out.append({"org": org, "network": names.get(u["network_id"], u["network_id"]),
                            "appliance": dev_names.get(u["serial"], u["serial"]), "serial": u["serial"],
                            "model": u["model"], "ha_role": u["ha_role"] if u["ha_enabled"] else None,
                            **link})

    elif kind == "vpn":
        all_names = scan.get("all_network_names", names)
        for n in scan["networks"]:
            st = statuses.get(n["id"])
            s2s = per.get(n["id"], {}).get("site_to_site") or {}
            mode = s2s.get("mode") or (st or {}).get("mode") or "none"
            if mode == "none" and not st:
                continue
            hubs = [all_names.get(h["hub_id"], h["hub_id"]) for h in s2s.get("hubs", [])]
            base = {"org": org, "network": n["name"], "mode": mode, "hubs": hubs}
            peers = (st or {}).get("meraki_peers", [])
            for p in peers:
                other = statuses.get(p["network_id"])
                if other is None:
                    side = "not visible" if p["network_id"] not in all_names else "no status"
                else:
                    side = "present" if any(q["network_id"] == n["id"] for q in other["meraki_peers"]) else "missing"
                out.append({**base, "peer": p.get("network_name") or all_names.get(p["network_id"], p["network_id"]),
                            "peer_type": "autovpn", "reachability": p["reachability"], "other_side": side})
            for p in (st or {}).get("third_party_peers", []):
                out.append({**base, "peer": p["name"], "peer_type": "ipsec", "peer_ip": p.get("public_ip"),
                            "reachability": p["reachability"], "other_side": "n/a"})
            if not peers and not (st or {}).get("third_party_peers") and mode != "none":
                out.append({**base, "peer": "(none)", "peer_type": "", "reachability": "",
                            "other_side": "", "problem": "no hubs configured" if mode == "spoke" and not hubs else "no peers"})

    elif kind == "routes":
        for n in scan["networks"]:
            routes = per.get(n["id"], {}).get("static_routes")
            if routes is None:
                continue
            in_vpn = set(vpn_subnets(scan, n["id"]))
            for r in routes:
                out.append({"org": org, "network": n["name"], **r, "in_vpn": r["subnet"] in in_vpn})

    elif kind == "firewall":
        for n in scan["networks"]:
            for r in per.get(n["id"], {}).get("firewall") or []:
                out.append({"org": org, "network": n["name"], **r})

    elif kind == "neighbors":
        # Each device's own per-port report first: it names the local port,
        # VLAN and capabilities. Then link-layer links no port report covered.
        dev_names = device_names(scan)
        macs = scan.get("all_device_macs") or {}
        for n in scan["networks"]:
            parts = per.get(n["id"], {})
            lan_ips = {d["lan_ip"]: d["serial"] for d in scan["devices"]
                       if d.get("network_id") == n["id"] and d.get("lan_ip")}
            covered = set()
            for serial, entries in ((parts.get("neighbors") or {}).get("by_device") or {}).items():
                for e in entries or []:
                    remote = macs.get(e.get("mac") or "") or lan_ips.get(e.get("mgmt_ip") or "")
                    remote = remote if remote != serial else None
                    covered.add((serial, norm_port(e.get("port"))))
                    if remote:
                        covered.add((remote, norm_port(e.get("remote_port"))))
                    out.append({"org": org, "network": n["name"], "device": dev_names.get(serial, serial),
                                "port": e.get("port"),
                                "neighbor": dev_names.get(remote, remote) if remote else e.get("name") or "",
                                "neighbor_port": e.get("remote_port"), "protocol": e.get("protocol"),
                                "neighbor_meraki": bool(remote), "endpoint": not remote and is_endpoint(e),
                                "platform": "" if remote else e.get("platform") or "",
                                "mgmt_ip": e.get("mgmt_ip") or "", "native_vlan": e.get("native_vlan"),
                                "capabilities": e.get("capabilities") or "",
                                "description": "" if remote else e.get("description") or ""})

            topo = parts.get("topology")
            if not topo:
                continue
            nodes = topo.get("nodes", {})

            def describe(end):
                info = nodes.get(end["node"], {})
                serial = end.get("serial") or info.get("serial")
                if serial:
                    return {"serial": serial, "name": dev_names.get(serial, serial), "meraki": True,
                            "platform": "", "mgmt_ip": ""}
                return {"serial": None, "name": info.get("name") or end["node"], "meraki": False,
                        "platform": info.get("platform") or "", "mgmt_ip": info.get("mgmt_ip") or ""}

            for link in topo.get("links", []):
                a, b = describe(link["a"]), describe(link["b"])
                pa, pb = link["a"].get("port"), link["b"].get("port")
                if not a["meraki"] and b["meraki"]:
                    a, b, pa, pb = b, a, pb, pa
                if (a["serial"], norm_port(pa)) in covered or (b["serial"] and (b["serial"], norm_port(pb)) in covered):
                    continue
                out.append({"org": org, "network": n["name"], "device": a["name"], "port": pa,
                            "neighbor": b["name"], "neighbor_port": pb, "protocol": link.get("protocol"),
                            "neighbor_meraki": b["meraki"], "endpoint": False, "platform": b["platform"],
                            "mgmt_ip": b["mgmt_ip"], "native_vlan": None, "capabilities": "", "description": ""})
    return out


# --------------------------------------------------------------- filters ---

def port_matches(ports: List[str], port: int) -> bool:
    for p in ports:
        p = p.strip().lower()
        if p in ("any", ""):
            return True
        if "-" in p:
            lo, _, hi = p.partition("-")
            if lo.isdigit() and hi.isdigit() and int(lo) <= port <= int(hi):
                return True
        elif p.isdigit() and int(p) == port:
            return True
    return False


def address_matches(entries: List[str], wanted: str) -> bool:
    """Does a rule side admit ``wanted`` (an IP, a CIDR, or 'any')?

    Only CIDRs and Any can be judged. Meraki also allows VLAN(n).*, policy
    objects and FQDNs; those don't match here (they'd need the VLAN table or
    the object definitions) — which is why a CIDR query can miss a rule
    written as VLAN(30).*. Search for those with --name or read the table.
    """
    if wanted.lower() == "any":
        return any(e.lower() == "any" for e in entries)
    try:
        target = ipaddress.ip_network(wanted, strict=False)
    except ValueError:
        return any(matches_any(e, [wanted]) for e in entries)
    for e in entries:
        if e.lower() == "any":
            return True
        try:
            net = ipaddress.ip_network(e, strict=False)
        except ValueError:
            continue
        if net.version == target.version and net.overlaps(target):
            return True
    return False


def subnet_matches(subnet: Optional[str], wanted: str) -> bool:
    if not subnet:
        return False
    try:
        return ipaddress.ip_network(subnet, strict=False).overlaps(ipaddress.ip_network(wanted, strict=False))
    except (ValueError, TypeError):
        return False


def keep(obj: Dict[str, Any], args, kind: str) -> bool:
    name_field = {"networks": "network", "devices": "name", "vlans": "name", "uplinks": "appliance",
                  "vpn": "peer", "routes": "name", "firewall": "comment", "neighbors": "device"}[kind]
    if args.name and not matches_any(obj.get(name_field), args.name):
        return False
    if getattr(args, "tag", None) and not any(matches_any(t, args.tag) for t in obj.get("tags", [])):
        return False

    if kind == "devices":
        if args.type and obj["product_type"].lower() != args.type.lower():
            return False
        if args.model and not matches_any(obj["model"], args.model):
            return False
        if args.status and obj["status"] != args.status:
            return False
        if args.problems and obj["status"] == "online":
            return False
    elif kind == "networks":
        if args.type and args.type not in obj["product_types"]:
            return False
    elif kind == "vlans":
        if args.subnet and not subnet_matches(obj.get("subnet"), args.subnet):
            return False
        if args.overlaps and not obj["overlaps"]:
            return False
        if args.in_vpn and not obj["in_vpn"]:
            return False
    elif kind == "uplinks":
        if args.status and (obj.get("status") or "").lower() != args.status.lower():
            return False
        if args.problems and (obj.get("status") or "") != "failed":
            return False
    elif kind == "vpn":
        if args.peer and not matches_any(obj["peer"], args.peer):
            return False
        if args.third_party and obj["peer_type"] != "ipsec":
            return False
        if args.problems and not problem_of(obj):
            return False
    elif kind == "routes":
        if args.subnet and not subnet_matches(obj.get("subnet"), args.subnet):
            return False
        if args.disabled and obj["enabled"]:
            return False
    elif kind == "firewall":
        if obj["default"] and not args.defaults:
            return False
        if args.policy and obj["policy"] != args.policy:
            return False
        if args.proto and obj["protocol"] not in ("any", args.proto):
            return False
        if args.port is not None and not port_matches(obj["dst_port"], args.port):
            return False
        if args.src and not address_matches(obj["src"], args.src):
            return False
        if args.dst and not address_matches(obj["dst"], args.dst):
            return False
    elif kind == "neighbors":
        if args.device and not (matches_any(obj["device"], args.device) or matches_any(obj["neighbor"], args.device)):
            return False
        if args.non_meraki and obj["neighbor_meraki"]:
            return False
        if args.no_endpoints and obj["endpoint"]:
            return False
    return True


def problem_of(row: Dict[str, Any]) -> str:
    if row.get("problem"):
        return row["problem"]
    if row.get("reachability") and row["reachability"] != "reachable":
        return row["reachability"]
    if row.get("other_side") == "missing":
        return "other side doesn't list this network"
    return ""


# ---------------------------------------------------------------- render ---

HEADERS = {
    "orgs": ["ORGANIZATION", "ID", "API", "LICENSING", "REGION"],
    "networks": ["NETWORK", "PRODUCTS", "TAGS", "DEVICES", "AUTOVPN", "TIME ZONE", "ID"],
    "devices": ["NETWORK", "NAME", "MODEL", "TYPE", "STATUS", "LAN IP", "PUBLIC IP", "FIRMWARE", "SERIAL", "TAGS"],
    "vlans": ["NETWORK", "VLAN", "NAME", "SUBNET", "MX IP", "DHCP", "IN VPN", "OVERLAPS"],
    "uplinks": ["NETWORK", "APPLIANCE", "HA", "IF", "STATUS", "IP", "PUBLIC IP", "GATEWAY", "DNS"],
    "vpn": ["NETWORK", "MODE", "HUBS", "PEER", "TYPE", "REACHABILITY", "OTHER SIDE", "PROBLEM"],
    "routes": ["NETWORK", "NAME", "SUBNET", "NEXT HOP", "VLAN", "ENABLED", "IN VPN"],
    "firewall": ["NETWORK", "#", "POLICY", "PROTO", "SOURCE", "SPORT", "DEST", "DPORT", "COMMENT"],
    "neighbors": ["NETWORK", "DEVICE", "PORT", "NEIGHBOR", "PORT", "PROTO", "VLAN", "PLATFORM", "MGMT IP"],
}


def yes(value: Any) -> str:
    return "yes" if value else "no"


def row_of(obj: Dict[str, Any], kind: str, cap: Optional[int]) -> List[str]:
    s = lambda v: "" if v is None else str(v)  # noqa: E731
    if kind == "orgs":
        return [obj["name"], obj["id"], "on" if obj["api_enabled"] else "off", s(obj.get("licensing")), s(obj.get("region"))]
    if kind == "networks":
        return [obj["network"], join_list(obj["product_types"], cap), join_list(obj["tags"], cap),
                str(obj["devices"]), s(obj["vpn_mode"]), s(obj["time_zone"]), obj["id"]]
    if kind == "devices":
        return [obj["network"], obj["name"] or "", obj["model"], obj["product_type"], obj["status"],
                s(obj["lan_ip"]), s(obj["public_ip"]), s(obj["firmware"]), obj["serial"], join_list(obj["tags"], cap)]
    if kind == "vlans":
        return [obj["network"], "-" if obj["id"] is None else str(obj["id"]), obj["name"], s(obj["subnet"]),
                s(obj["appliance_ip"]), s(obj["dhcp"]), yes(obj["in_vpn"]), join_list(obj["overlaps"], cap)]
    if kind == "uplinks":
        return [obj["network"], obj["appliance"], s(obj["ha_role"]), s(obj["interface"]), s(obj["status"]),
                s(obj["ip"]), s(obj["public_ip"]), s(obj["gateway"]), join_list(obj["dns"], cap)]
    if kind == "vpn":
        peer = obj["peer"] + (f" ({obj['peer_ip']})" if obj.get("peer_ip") else "")
        return [obj["network"], obj["mode"], join_list(obj["hubs"], cap), peer, obj["peer_type"],
                obj["reachability"], obj["other_side"], problem_of(obj)]
    if kind == "routes":
        return [obj["network"], obj["name"], s(obj["subnet"]), s(obj["gateway_ip"]), s(obj["gateway_vlan_id"]),
                yes(obj["enabled"]), yes(obj["in_vpn"])]
    if kind == "firewall":
        return [obj["network"], str(obj["index"]), obj["policy"], obj["protocol"], join_list(obj["src"], cap),
                join_list(obj["src_port"], cap), join_list(obj["dst"], cap), join_list(obj["dst_port"], cap),
                obj["comment"]]
    if kind == "neighbors":
        return [obj["network"], obj["device"], s(obj["port"]), obj["neighbor"] + ("" if obj["neighbor_meraki"] else " *"),
                s(obj["neighbor_port"]), (obj["protocol"] or "").upper(), s(obj["native_vlan"]),
                obj["platform"][:CELL_WIDTH], obj["mgmt_ip"]]
    raise ValueError(kind)


def render(objects: List[Dict[str, Any]], args, kind: str) -> None:
    multi = getattr(args, "multi_org", False)
    if args.output in ("json", "yaml"):
        data = [{k: v for k, v in o.items() if not k.startswith("_")} for o in objects]
        if not multi:
            for o in data:
                o.pop("org", None)
        print(json.dumps(data, indent=2) if args.output == "json" else yaml_dump(data))
        return
    headers = (["ORG"] if multi else []) + HEADERS[kind]
    cap = None if args.output == "csv" or args.full else CELL_WIDTH
    rows = [([o.get("org", "")] if multi else []) + row_of(o, kind, cap) for o in objects]
    if args.output == "csv":
        writer = csv.writer(sys.stdout)
        writer.writerow(headers)
        writer.writerows(rows)
        return
    if not objects:
        note(f"No {NOUNS[kind]} match.")
        return
    print_table(headers, rows)
    if kind == "neighbors" and any(not o["neighbor_meraki"] for o in objects):
        note("\n* not a Meraki device in this scan (seen over LLDP/CDP)")
    if kind == "firewall":
        note("\nRules as written, in order: the first match is the one applied. "
             "Meraki's default allow-all is hidden; --defaults shows it.")


# ------------------------------------------------------------------ main ---

def scan_all(ingestor, orgs, kind, args) -> List[Dict[str, Any]]:
    """Stage two and the per-network reads, for each org."""
    plans = []
    for org in orgs:
        networks = ingestor.get_networks(org["id"])
        for n in networks:
            n["_org"] = org["name"]
        plans.append((org, networks))

    all_nets = [n for _, nets in plans for n in nets]
    wanted = choose_networks(all_nets, args.network, kind, len(orgs) > 1)
    args.network_patterns = wanted

    verb = "Reading" if isinstance(ingestor, SnapshotIngestor) else "Scanning"

    def one(plan):
        org, networks = plan
        ids = None if wanted is None else [n["id"] for n in networks if n["id"] in wanted]
        if ids is not None and not ids:
            return None
        note(f"{verb} {org['name']}...")
        try:
            scan = scan_organization(ingestor, org, PARTS[kind], ids, progress=note)
        except MerakiError as e:
            if len(orgs) == 1:
                raise
            note(f"  Skipped {org['name']}: {e.short}")
            return None
        scan["all_networks"] = networks
        for w in scan["warnings"]:
            note(f"  Couldn't read {w}")
        return scan

    with ThreadPoolExecutor(max_workers=2) as pool:
        scans = [s for s in pool.map(one, plans) if s]
    if not scans and orgs:
        raise SystemExit("Nothing to read: no chosen network is in these organizations.")
    return scans


def run_export(args) -> int:
    path = args.out or datetime.now().strftime("merakimap-snapshot-%Y%m%d-%H%M.yaml")
    try:
        open(path, "a").close()
    except OSError as e:
        raise SystemExit(out_error(path, e))
    live = MerakiIngestor()
    orgs = choose_orgs(live, args.org)
    note(f"Exporting {len(orgs)} organization(s); every network, every part. "
         f"Large organizations take a while (Meraki allows ~10 calls/s).")
    recorded = []
    for org in orgs:
        try:
            recorded.append(snapshot_organization(live, org, progress=note))
        except MerakiError as e:
            note(f"  Skipped {org['name']}: {e.short}")
    if not recorded:
        raise SystemExit("Every organization failed to export; nothing written.")
    for r in recorded:
        for w in r["warnings"]:
            note(f"  {r['name']}: couldn't read {w}")
    try:
        write_snapshot(path, recorded)
    except OSError as e:
        raise SystemExit(out_error(path, e))
    note(f"Wrote {path}: " + ", ".join([
        f"{len(recorded)} organization(s)",
        f"{sum(len(r['networks']) for r in recorded)} networks",
        f"{sum(len(r['devices']) for r in recorded)} devices",
    ]))
    return 0


def out_error(path: str, error: OSError) -> str:
    if isinstance(error, PermissionError):
        return (f"Can't write {path}: it's open in another program (Excel locks "
                f"files it has open) or the folder is read-only. Close it and rerun.")
    return f"Can't write {path}: {error.strerror or error}"


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    scope = common.add_argument_group("scope (asked for when left out)")
    scope.add_argument("--org", metavar="ORG", action="append",
                       help="organization name or ID; repeatable, wildcards allowed, '*' for all")
    scope.add_argument("--network", metavar="NET", action="append",
                       help="network name or ID; repeatable, wildcards allowed, '*' for all")
    common.add_argument("--name", action="append", metavar="GLOB", help="object name (repeat to OR)")
    common.add_argument("-o", "--output", choices=["table", "json", "yaml", "csv"], default="table")
    common.add_argument("--out", metavar="FILE",
                        help="write to FILE instead of the screen; use this rather than '>' for a CSV meant for Excel")
    common.add_argument("--full", action="store_true", help="don't shorten long lists in tables")
    common.add_argument("--file", metavar="SNAPSHOT",
                        help="read a 'merakimap export' snapshot instead of the API; no key needed")

    parser = argparse.ArgumentParser(
        prog="merakimap",
        description="Query Meraki networks, devices, VLANs, uplinks, VPN, routes, firewall rules "
                    "and LLDP/CDP links with the web app's API key.",
        epilog="Example: merakimap vpn --org '*' --network '*' --problems",
    )
    parser.add_argument("--version", action="version", version=f"merakimap {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    orgs = commands.add_parser("orgs", help="organizations this key can see")
    orgs.add_argument("-o", "--output", choices=["table", "json", "yaml", "csv"], default="table")
    orgs.add_argument("--file", metavar="SNAPSHOT")
    orgs.add_argument("--full", action="store_true", help=argparse.SUPPRESS)

    nets = commands.add_parser("networks", parents=[common], help="networks, with products, tags and VPN mode")
    nets.add_argument("--tag", action="append", metavar="GLOB")
    nets.add_argument("--type", help="has this product: appliance, switch, wireless, camera, ...")

    devs = commands.add_parser("devices", parents=[common], help="devices with live status")
    devs.add_argument("--type", help="appliance, switch, wireless, camera, sensor, cellularGateway")
    devs.add_argument("--model", action="append", metavar="GLOB")
    devs.add_argument("--status", choices=["online", "alerting", "offline", "dormant", "unknown"])
    devs.add_argument("--tag", action="append", metavar="GLOB")
    devs.add_argument("--problems", action="store_true", help="anything not online")

    vlans = commands.add_parser("vlans", parents=[common], help="appliance VLANs, with VPN membership and overlaps")
    vlans.add_argument("--subnet", metavar="IP|CIDR", help="VLANs whose subnet holds or overlaps this")
    vlans.add_argument("--overlaps", action="store_true",
                       help="VPN subnets another network in the org also puts into AutoVPN")
    vlans.add_argument("--in-vpn", action="store_true", help="only subnets in AutoVPN")

    ups = commands.add_parser("uplinks", parents=[common], help="appliance WAN uplinks, live")
    ups.add_argument("--status", help="active, ready, failed, not connected")
    ups.add_argument("--problems", action="store_true", help="failed uplinks")

    vpn = commands.add_parser("vpn", parents=[common], help="AutoVPN and third-party peers, both sides checked")
    vpn.add_argument("--peer", action="append", metavar="GLOB", help="peer network or IPsec peer name")
    vpn.add_argument("--third-party", action="store_true", help="only non-Meraki IPsec peers")
    vpn.add_argument("--problems", action="store_true",
                     help="unreachable, one-sided, or a spoke with no hubs")

    routes = commands.add_parser("routes", parents=[common], help="appliance static routes")
    routes.add_argument("--subnet", metavar="IP|CIDR")
    routes.add_argument("--disabled", action="store_true")

    fw = commands.add_parser("firewall", parents=[common], help="appliance L3 firewall rules, in order")
    fw.add_argument("--port", type=int, help="destination port the rule covers")
    fw.add_argument("--src", metavar="IP|CIDR|any", help="source the rule covers")
    fw.add_argument("--dst", metavar="IP|CIDR|any", help="destination the rule covers")
    fw.add_argument("--policy", choices=["allow", "deny"])
    fw.add_argument("--proto", choices=["tcp", "udp", "icmp", "icmp6"])
    fw.add_argument("--defaults", action="store_true", help="include Meraki's default allow-all rule")

    nb = commands.add_parser("neighbors", aliases=["links"], parents=[common], help="LLDP/CDP links")
    nb.add_argument("--device", action="append", metavar="GLOB", help="either end's name")
    nb.add_argument("--non-meraki", action="store_true", help="only links to non-Meraki neighbours")
    nb.add_argument("--no-endpoints", action="store_true", help="leave out phones and hosts")

    export = commands.add_parser("export", help="save everything to one YAML snapshot, readable later with --file")
    export.add_argument("--org", metavar="ORG", action="append",
                        help="organization name or ID; repeatable, wildcards allowed, '*' for all")
    export.add_argument("--out", metavar="FILE", help="default: merakimap-snapshot-YYYYMMDD-HHMM.yaml here")
    return parser


def open_ingestor(args):
    if getattr(args, "file", None):
        ing = SnapshotIngestor(args.file, warn=note)
        note(f"Snapshot {args.file}: taken {ing.taken} by merakimap {ing.version}")
        return ing
    return MerakiIngestor()


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    kind = "neighbors" if args.command == "links" else args.command
    if kind == "export":
        return run_export(args)

    ingestor = open_ingestor(args)
    if kind == "orgs":
        args.name = None
        orgs = sorted(ingestor.get_organizations(), key=lambda o: o["name"].lower())
        args.out = None
        if args.output in ("json", "yaml"):
            print(json.dumps(orgs, indent=2) if args.output == "json" else yaml_dump(orgs))
        else:
            rows = [row_of(o, "orgs", None) for o in orgs]
            if args.output == "csv":
                csv.writer(sys.stdout).writerows([HEADERS["orgs"]] + rows)
            else:
                print_table(HEADERS["orgs"], rows)
        return 0

    if args.out:
        try:
            open(args.out, "a").close()
        except OSError as e:
            raise SystemExit(out_error(args.out, e))

    if isinstance(ingestor, SnapshotIngestor) and not args.org:
        orgs = ingestor.get_organizations()
    else:
        orgs = choose_orgs(ingestor, args.org)
    args.multi_org = len(orgs) > 1
    scans = scan_all(ingestor, orgs, kind, args)

    if _prompted:
        if args.network:
            nets = " ".join(f"--network '{n}'" for n in args.network)
        elif args.network_patterns is None:
            nets = "--network '*'"
        else:
            nets = " ".join(f"--network '{n['name']}'" for s in scans for n in s["networks"])
        names = " ".join(f"--org '{o['name']}'" for o in orgs)
        note(f"Next time, skip the questions with: {names} {nets}")
    note()

    objects = [o for scan in scans for o in build_objects(scan, kind)]
    selected = [o for o in objects if keep(o, args, kind)]

    if args.out:
        encoding = "utf-8-sig" if args.output == "csv" else "utf-8"
        try:
            with open(args.out, "w", encoding=encoding, newline="") as handle, \
                    contextlib.redirect_stdout(handle):
                render(selected, args, kind)
        except OSError as e:
            raise SystemExit(out_error(args.out, e))
        note(f"Wrote {len(selected)} {NOUNS[kind]} to {args.out}")
    else:
        if args.output == "csv":
            sys.stdout.reconfigure(newline="")
        render(selected, args, kind)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except NoApiKey as e:
        sys.exit(str(e))
    except MerakiError as e:
        sys.exit(f"Meraki API request failed: {e.short}")
    except SnapshotError as e:
        sys.exit(str(e))
    except (KeyboardInterrupt, EOFError):
        note()
        sys.exit(130)
