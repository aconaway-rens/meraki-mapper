# Meraki Mapper — Architecture

```
┌──────────────────────────────────────────────────────────────────────┐
│                               BROWSER                                │
│  index.html + app.js — no credentials, plain same-origin fetch()     │
│                                                                      │
│  Cytoscape.js 3.28.1 (vendored)                                      │
│    Compound nodes: Organization → Network → Device / Neighbour       │
│    Edges: link (LLDP/CDP) · autovpn (pair, both sides) · IPsec       │
│    Custom layout: hubs on top (edge-down), devices tiered inward     │
│    Network filter, render limit, drill-down — all client-side        │
│    PNG export (cy.png) · JSON export (/api/graph/json)               │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ GET  /api/identity       (whose key)
                               │ GET  /api/organizations
                               │ POST /api/scan           {org_ids}
                               │ GET  /api/graph
                               ▼
┌──────────────────────────────────────────────────────────────────────┐
│                FLASK (Gunicorn: 1 worker, 4 threads)                 │
│                                                                      │
│  app.py ── get_ingestor() ─┬─ MerakiIngestor(DashboardClient)        │
│                            └─ SnapshotIngestor(file)  if MERAKI_SNAPSHOT
│                                                                      │
│  scan_organization(ingestor, org, WEB_PARTS)    meraki_ingest.py     │
│     org-wide:  networks · devices+statuses · uplink statuses         │
│                VPN statuses · third-party peers                      │
│     per net:   vlans · siteToSiteVpn · staticRoutes · linkLayer      │
│     per device (MX/MS/MR/MG): lldpCdp — per-port neighbours          │
│  TopologyGraph.build_from_scans(scans)          graph_builder.py     │
│                                                                      │
│  merakimap.py (CLI) uses the same ingestors and scan_organization,   │
│  adding the firewall part; export writes what every getter returned. │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ HTTPS GET only, Bearer <API key>
                               │ ≤ 8 req/s (shared throttle), 429 → Retry-After
                               ▼
┌──────────────────────────────────────────────────────────────────────┐
│               MERAKI DASHBOARD API v1 (api.meraki.com)               │
└──────────────────────────────────────────────────────────────────────┘
```

The Dashboard API is the only network destination. Discovered topology stays
in the Flask process's memory and is never sent anywhere else.

## Layers

**`meraki_client.py`** — the only code that talks to Meraki. GET-only. Spaces
requests across all threads (`MERAKI_MAX_RPS`, default 8), retries 429 after
`Retry-After` and 5xx with back-off, follows `Link: rel=next` pagination, and
follows redirects itself — `requests` would drop the Authorization header on a
cross-host redirect, and following one off Meraki's domain would hand the key
to someone else, so both a redirect and a next-page link must stay within the
base URL's domain.

**`meraki_ingest.py`** — one getter per Dashboard read, each returning plain
dicts in this app's field names. `scan_organization` composes them: the
org-wide reads always, per-network reads only for the networks and parts
asked for, only where the network has the product (no VLAN call to a
wireless-only network), and in parallel under the client's throttle. A part
that fails for one network becomes a warning; failing the org-wide skeleton
fails the org. Also holds the analysis both front ends share: which subnets a
network puts into AutoVPN, and which of those overlap another network's.

**`snapshot.py`** — `snapshot_organization` records every getter's answer;
`SnapshotIngestor` answers the same getters from the file, so everything
above the ingest layer can't tell a snapshot from the API. YAML is written and
read here without a library.

**`graph_builder.py`** — builds nodes and edges from scans:

- Devices are keyed by serial across every scanned org, so a link reported in
  one network's topology can end on a device in another.
- AutoVPN: each appliance's VPN status lists its peers and their reachability.
  Records are grouped by unordered network pair into one edge whose state
  comes from both sides (`up`, `down`, `one_sided`, `unknown`). The edge ends
  on the appliance the VPN status names — the HA primary — and points spoke →
  hub.
- A peer network outside the scan becomes a placeholder rather than a dangling
  edge.
- Physical links come from two reads: the network's link-layer topology, and
  each device's per-port LLDP/CDP. A neighbour is a scanned device when its
  MAC is one (or its management IP is a LAN IP in the same network);
  otherwise it's a neighbour card, found again by MAC or name so both reads
  share it. Reports of one cable merge into one edge when a port they both
  name agrees (port names are compared loosely: `GigabitEthernet1/0/8` is
  `Gi1/0/8`, `Port 8` is `8`). Phones and hosts — judged from advertised
  capabilities — are listed on the device, not drawn.
- Network-level problems (spoke with no hubs, overlapping VPN subnets) are
  attached to the network node, where both the problems list and the drill-down
  read them.

**`app.js`** — the custom layout positions leaves only (Cytoscape sizes
compounds from their children) and measures each container after its contents
land. Collapsing removes a busy network's switches and APs from the graph
rather than hiding them — `display:none` children leave a stub the layout
can't measure — and holds them aside to put back without a rescan; edges are
re-wired whenever both ends are present again.

## Authentication

A Dashboard API key, from `MERAKI_DASHBOARD_API_KEY` (or `MERAKI_API_KEY`),
sent as a Bearer token. Meraki has no ambient identity to borrow the way Azure
has managed identities, so the key is the one thing to configure. The app has
no per-user authorization: every request it serves reads as that key, which is
why it binds to loopback by default.

## Libraries

| Where | Package | Purpose |
|---|---|---|
| Frontend (vendored) | Cytoscape.js 3.28.1 | Graph rendering, compound nodes |
| Backend | Flask ≥3.0 | HTTP routing, templates |
| | Gunicorn ≥21.2 | WSGI server |
| | requests ≥2.31 | Dashboard API |
| | python-dotenv ≥1.0 | Optional app/.env |

No Meraki SDK: the official one writes log files by default, follows
redirects through `requests`, and covers several hundred endpoints this app
doesn't use. The handful it needs fit in one small client whose behaviour is
easy to read and test.
