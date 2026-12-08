"""Snapshots: one YAML file holding what each Dashboard call returned.

``merakimap export`` records every getter's answer, per organization and per
network; ``SnapshotIngestor`` answers the same getters from the file. Every
CLI command and the web app (``MERAKI_SNAPSHOT=file``) therefore read a
snapshot exactly as they read the API, with no key and no network access.

The YAML here is written and read without a YAML library. The reader parses
what the writer writes, and only that: block maps and lists two spaces deep,
flow lists of scalars, and scalars that are plain or a JSON string. A
hand-edited file that strays outside it is reported with a line number.
"""

import copy
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from meraki_ingest import ALL_PARTS, MerakiError, count_reads, plan_parts, read_part
from version import __version__

logger = logging.getLogger(__name__)

SNAPSHOT_FORMAT = 1
SNAPSHOT_KEY = "merakimap_snapshot"

# ------------------------------------------------------------------ write ---

YAML_RESERVED = {"", "~", "null", "true", "false", "yes", "no", "on", "off", "y", "n"}
YAML_PLAIN = re.compile(r"^[A-Za-z0-9_(][A-Za-z0-9_ ./()-]*$")
YAML_NUMBER = re.compile(r"^[-+]?(\d[\d_]*(\.\d*)?|\.\d+)([eE][-+]?\d+)?$|^0[xXoO]")
YAML_DATE = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}")
YAML_FLOW_WIDTH = 80


def yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if (
        YAML_PLAIN.match(text) and not text.endswith(" ")
        and text.lower() not in YAML_RESERVED
        and not YAML_NUMBER.match(text) and not YAML_DATE.match(text)
    ):
        return text
    # A JSON string is a valid YAML double-quoted scalar, escapes and all.
    return json.dumps(text, ensure_ascii=False)


def yaml_inline(value: Any) -> Optional[str]:
    """``value`` on one line, or None if it needs a block."""
    if isinstance(value, dict):
        return "{}" if not value else None
    if isinstance(value, list):
        if any(isinstance(v, (dict, list)) for v in value):
            return None
        flow = "[" + ", ".join(yaml_scalar(v) for v in value) + "]"
        return flow if len(flow) <= YAML_FLOW_WIDTH else None
    return yaml_scalar(value)


def yaml_lines(value: Any, indent: int = 0) -> List[str]:
    pad = "  " * indent
    lines: List[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            inline = yaml_inline(item)
            if inline is not None:
                lines.append(f"{pad}{yaml_scalar(key)}: {inline}")
            else:
                lines.append(f"{pad}{yaml_scalar(key)}:")
                lines.extend(yaml_lines(item, indent + 1))
    else:
        for item in value:
            inline = yaml_inline(item)
            if inline is not None:
                lines.append(f"{pad}- {inline}")
            else:
                # The item's block, with its first line moved up beside the dash.
                block = yaml_lines(item, indent + 1)
                lines.append(f"{pad}- {block[0].lstrip()}")
                lines.extend(block[1:])
    return lines


def yaml_dump(value: Any) -> str:
    if isinstance(value, (dict, list)) and value:
        return "\n".join(yaml_lines(value))
    return yaml_inline(value) or "[]"


# ------------------------------------------------------------------- read ---

class YamlError(ValueError):
    pass


def _yaml_value(text: str, line: int) -> Any:
    if text.startswith('"'):
        try:
            value, end = json.JSONDecoder().raw_decode(text)
        except ValueError:
            raise YamlError(f"line {line}: bad quoted string")
        if text[end:].strip():
            raise YamlError(f"line {line}: unexpected text after a string")
        return value
    if text == "{}":
        return {}
    if text.startswith("["):
        return _yaml_flow(text, line)
    if text in ("null", "~"):
        return None
    if text in ("true", "false"):
        return text == "true"
    if YAML_NUMBER.match(text):
        try:
            return int(text)
        except ValueError:
            try:
                return float(text)
            except ValueError:
                return text
    return text


def _yaml_flow(text: str, line: int) -> List[Any]:
    if not text.endswith("]"):
        raise YamlError(f"line {line}: unclosed list")
    body, items, i = text[1:-1], [], 0
    while i < len(body):
        while i < len(body) and body[i] == " ":
            i += 1
        if i >= len(body):
            break
        if body[i] == '"':
            try:
                value, end = json.JSONDecoder().raw_decode(body, i)
            except ValueError:
                raise YamlError(f"line {line}: bad quoted string in list")
            items.append(value)
            i = end
        else:
            end = body.find(",", i)
            end = len(body) if end < 0 else end
            items.append(_yaml_value(body[i:end].strip(), line))
            i = end
        while i < len(body) and body[i] == " ":
            i += 1
        if i < len(body):
            if body[i] != ",":
                raise YamlError(f"line {line}: expected ',' in list")
            i += 1
    return items


def _yaml_key(text: str, line: int):
    """Split ``key: rest`` into (key, rest), or None if it isn't a map entry."""
    if text.startswith('"'):
        try:
            key, end = json.JSONDecoder().raw_decode(text)
        except ValueError:
            return None
        rest = text[end:]
    else:
        colon = text.find(":")
        if colon < 0:
            return None
        key, rest = text[:colon], text[colon:]
        if not YAML_PLAIN.match(key):
            return None
    if rest == ":":
        return key, ""
    if rest.startswith(": "):
        return key, rest[2:]
    return None


def yaml_load(text: str) -> Any:
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.startswith("#"):
            continue
        stripped = raw.lstrip(" ")
        lines.append([len(raw) - len(stripped), stripped.rstrip(), number])
    if not lines:
        return None
    if len(lines) == 1 and lines[0][0] == 0 and _yaml_key(lines[0][1], 1) is None \
            and not lines[0][1].startswith("- "):
        return _yaml_value(lines[0][1], lines[0][2])

    def block(i: int, indent: int):
        if lines[i][1].startswith("- "):
            out: List[Any] = []
            while i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
                rest = lines[i][1][2:]
                if rest.startswith("- ") or _yaml_key(rest, lines[i][2]) is not None:
                    lines[i] = [indent + 2, rest, lines[i][2]]
                    value, i = block(i, indent + 2)
                else:
                    value, i = _yaml_value(rest, lines[i][2]), i + 1
                out.append(value)
            return out, i
        mapping: Dict[str, Any] = {}
        while i < len(lines) and lines[i][0] == indent and not lines[i][1].startswith("- "):
            entry = _yaml_key(lines[i][1], lines[i][2])
            if entry is None:
                raise YamlError(f"line {lines[i][2]}: expected 'key: value'")
            key, rest = entry
            if rest:
                mapping[key], i = _yaml_value(rest, lines[i][2]), i + 1
            else:
                if i + 1 >= len(lines) or lines[i + 1][0] <= indent:
                    raise YamlError(f"line {lines[i][2]}: '{key}:' has nothing under it")
                mapping[key], i = block(i + 1, lines[i + 1][0])
        return mapping, i

    value, i = block(0, lines[0][0])
    if i < len(lines):
        raise YamlError(f"line {lines[i][2]}: indentation doesn't match the lines above")
    return value


# --------------------------------------------------------------- snapshot ---

def snapshot_organization(
    ingestor: Any, org: Dict[str, Any], progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Every getter's answer for one org, every part for every network.

    A per-network part that fails is left out of the record for that network
    (and noted), which a reader sees as "not recorded" rather than as empty.
    """
    from concurrent.futures import ThreadPoolExecutor

    org_id = org["id"]
    record: Dict[str, Any] = {
        "id": org_id,
        "name": org["name"],
        "api_enabled": org.get("api_enabled", True),
        "licensing": org.get("licensing"),
        "region": org.get("region"),
        "networks": ingestor.get_networks(org_id),
        "devices": ingestor.get_devices(org_id),
    }
    warnings: List[str] = []
    for key, getter in (("uplinks", ingestor.get_uplinks),
                        ("vpn_statuses", ingestor.get_vpn_statuses),
                        ("third_party_peers", ingestor.get_third_party_peers)):
        try:
            record[key] = getter(org_id)
        except MerakiError as e:
            warnings.append(f"{key.replace('_', ' ')}: {e.short}")

    jobs = plan_parts(record["networks"], record["devices"], ALL_PARTS)
    if progress:
        progress(f"  {org['name']}: {len(record['networks'])} networks, {count_reads(jobs)} reads")

    per_network: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for net, part, value, error in pool.map(lambda job: read_part(ingestor, job), jobs):
            if error:
                warnings.append(f"{net['name']} {part.replace('_', ' ')}: {error}")
            else:
                per_network.setdefault(net["id"], {})[part] = value
    record["per_network"] = per_network
    record["warnings"] = warnings
    return record


def write_snapshot(path: str, orgs: List[Dict[str, Any]]) -> Dict[str, Any]:
    snapshot = {
        SNAPSHOT_KEY: SNAPSHOT_FORMAT,
        "taken": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "merakimap_version": __version__,
        "organizations": orgs,
    }
    name = os.path.basename(path)
    header = [
        f"# merakimap snapshot of {len(orgs)} organization(s), taken {snapshot['taken']}.",
        "# Read it back with any command plus --file, e.g.:",
        f"#   python app/merakimap.py vpn  --file {name} --problems",
        f"#   python app/merakimap.py vlans --file {name} --overlaps",
        f"# Or draw it: MERAKI_SNAPSHOT={name} python app/app.py",
        "# VPN pre-shared keys and other secrets are not included.",
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write("\n".join(header + yaml_lines(snapshot)) + "\n")
    return snapshot


class SnapshotError(Exception):
    pass


class SnapshotIngestor:
    """Answers MerakiIngestor's getters from a ``merakimap export`` file."""

    def __init__(self, path: str, warn: Optional[Callable[[str], None]] = None):
        self.path = path
        self.warn = warn or (lambda message: print(message, file=sys.stderr))
        try:
            with open(path, encoding="utf-8-sig") as handle:
                text = handle.read()
        except OSError as e:
            raise SnapshotError(f"Can't read {path}: {e.strerror or e}")
        try:
            data = json.loads(text) if text.lstrip().startswith("{") else yaml_load(text)
        except (YamlError, ValueError) as e:
            raise SnapshotError(f"{path} isn't a readable snapshot: {e}")
        if not isinstance(data, dict) or SNAPSHOT_KEY not in data:
            raise SnapshotError(
                f"{path} isn't a merakimap snapshot. Make one with: merakimap export --org '*'\n"
                f"(a file from -o yaml is a report; it can't be read back.)"
            )
        self.taken = data.get("taken", "?")
        self.version = data.get("merakimap_version", "?")
        self.orgs = {str(o["id"]): o for o in data.get("organizations") or []}
        self.network_org = {
            n["id"]: org_id for org_id, o in self.orgs.items() for n in o.get("networks") or []
        }
        self._warned: set = set()

    def _note_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self.warn(message)

    def _org(self, org_id: str, key: str, empty: Any) -> Any:
        org = self.orgs.get(str(org_id))
        if org is None:
            raise MerakiError(f"organization {org_id} isn't in this snapshot", 404)
        if key not in org:
            self._note_once(key, f"This snapshot has no {key.replace('_', ' ')} recorded.")
        # Deep-copied: callers annotate what they're given.
        return copy.deepcopy(org.get(key, empty))

    def _net(self, network_id: str, part: str) -> Any:
        org_id = self.network_org.get(network_id)
        if org_id is None:
            raise MerakiError(f"network {network_id} isn't in this snapshot", 404)
        parts = (self.orgs[org_id].get("per_network") or {}).get(network_id) or {}
        if part not in parts:
            # The export couldn't read it, or the network lacks the product.
            raise MerakiError(f"{part.replace('_', ' ')} not recorded in this snapshot", 404)
        return copy.deepcopy(parts[part])

    def describe(self) -> Dict[str, Any]:
        return {
            "authenticated": True,
            "source": "snapshot",
            "identity": f"snapshot {os.path.basename(self.path)}",
            "taken": self.taken,
            "version": self.version,
            "organization_count": len(self.orgs),
        }

    def get_organizations(self):
        return [{
            "id": org_id, "name": o.get("name") or org_id,
            "api_enabled": o.get("api_enabled", True),
            "licensing": o.get("licensing"), "region": o.get("region"),
        } for org_id, o in self.orgs.items()]

    def get_networks(self, org_id):
        return self._org(org_id, "networks", [])

    def get_devices(self, org_id):
        return self._org(org_id, "devices", [])

    def get_uplinks(self, org_id):
        return self._org(org_id, "uplinks", [])

    def get_vpn_statuses(self, org_id):
        return self._org(org_id, "vpn_statuses", [])

    def get_third_party_peers(self, org_id):
        return self._org(org_id, "third_party_peers", [])

    def get_vlans(self, network_id):
        return self._net(network_id, "vlans")

    def get_site_to_site(self, network_id):
        return self._net(network_id, "site_to_site")

    def get_static_routes(self, network_id):
        return self._net(network_id, "static_routes")

    def get_firewall(self, network_id):
        return self._net(network_id, "firewall")

    def get_topology(self, network_id):
        return self._net(network_id, "topology")

    def get_neighbors(self, network_id, serials=None):
        # Snapshots from before v0.2.0 have no per-port neighbours; the
        # link-layer topology still draws, so that's a note, not a failure.
        try:
            return self._net(network_id, "neighbors")
        except MerakiError:
            if network_id in self.network_org:
                self._note_once("neighbors", "This snapshot has no per-port LLDP/CDP neighbours recorded.")
                return {"by_device": {}, "errors": []}
            raise
