> **Note:** This project was generated with the assistance of [Claude](https://claude.ai) by Anthropic.

# Meraki Mapper

A web application that draws Cisco Meraki topology — organizations, networks,
devices, LLDP/CDP links, AutoVPN and third-party IPsec tunnels — as an
interactive diagram, with a command-line tool for the questions a diagram
can't answer. The sibling of [Azure Mapper](https://github.com/aconaway-rens/azure-mapper),
built the same way.

Everything runs locally. The app talks to the Meraki Dashboard API and nothing
else; no topology data leaves the host it runs on.

## Features

- **Read-only by construction** — the API client can only send GET. A
  Dashboard API key carries its admin's full rights, so a tool that only reads
  shouldn't be one bug away from writing. A read-only org admin's key is all
  it needs.
- **One key, no app registration** — set `MERAKI_DASHBOARD_API_KEY` (the name
  Cisco's own SDK reads) in the environment or `app/.env`. The sidebar shows
  whose key it is.
- **Rate-limit aware** — Meraki allows about 10 calls a second per
  organization. Calls are spaced under that, a 429 waits as long as Meraki
  says, and organization-wide endpoints are used wherever Meraki has one, so
  scanning a 200-network org costs a handful of org calls plus a few per
  network rather than dozens. The exception is per-port LLDP/CDP, which
  Meraki only offers per device: one call per appliance, switch and AP,
  roughly two minutes for 1,000 of them.
- **Interactive diagram** using Cytoscape.js compound nodes:
  - Organizations (when several) holding networks holding devices
  - Devices in tiers from the edge inward — appliances, then switches (core
    above access, by LLDP hop distance), APs, cameras and sensors — colored
    by product, outlined amber when alerting and dashed red when offline
  - Appliances show each WAN uplink and its state; an HA pair shows which is
    primary and which the spare
  - **Physical links** from each network's LLDP/CDP topology *and* from what
    every appliance, switch and AP hears on each of its own ports, merged so
    one cable is one edge, port to port. That includes links between networks
    (an AP network hanging off a switch network) and non-Meraki gear — a
    Catalyst core, a Nexus, an HP closet switch, a firewall — drawn as dotted
    cards with the platform, version and management IP they advertise.
    Phones and hosts are listed on the switch's detail panel, not drawn
  - **AutoVPN** as one edge per pair of networks, judged from both sides:
    green when both report the other reachable, red when either says
    unreachable, amber when only one side lists the other. Arrows point at the
    hubs; hub-to-hub is double-headed
  - **Third-party IPsec peers** in their own box, tunnels coloured by
    reachability; a configured peer no appliance uses is drawn faded
  - Hubs on top, drawn edge-down (appliance at the bottom of the box) so spoke
    tunnels land on it without crossing the hub's switches and APs
  - A VPN peer network the scan can't see ends at a dotted "not scanned"
    placeholder rather than vanishing
- **Problems list** — what the scan found wrong, in one place: tunnels down or
  one-sided, overlapping subnets in AutoVPN, spokes with no hubs, failed
  uplinks, offline devices, unused IPsec peers, and reads that failed. Click
  one to drill into its network.
- **Overlap detection** — two networks putting overlapping subnets into
  AutoVPN (the copy-pasted branch config) are flagged; AutoVPN can route only
  one of them.
- **Several organizations in one diagram** — tick as many as you like; one
  that fails is skipped and named, the rest still draw. The ticked set is
  remembered in the browser.
- **Per-network render limit** — a network holding more switches, APs and
  other devices than the limit (default 30) collapses to its appliances and a
  summary, so a warehouse with 200 APs still reads. Appliances always stay
  drawn: tunnels need an end to land on.
- **Network drill-down** — click a network to expand it and dim everything
  but what it connects to. The sidebar lists its VLANs (and which are in VPN),
  static routes, uplinks, hubs, devices and problems — from the scan in
  memory, no round trip. Click any device, neighbour, peer or tunnel for its
  details. Esc, a click on empty canvas, or the sidebar button leaves.
- **Network filter** — tick networks (search matches names and tags) to
  narrow the diagram; the sidebar reports tunnels that now run off to hidden
  networks. Local to the browser; never re-queries Meraki.
- **Export** — the diagram as a PNG (what's on screen) or the scan as JSON
  (everything, collapsed networks included).
- **Snapshot mode** — `MERAKI_SNAPSHOT=file.yaml` draws a `merakimap export`
  file instead of the API: no key, no network, the same diagram.
- **No outbound internet required** beyond the Meraki API — Cytoscape is
  vendored.

## Try it without a key

A fictional two-organization estate with problems planted in it ships in
[`samples/`](samples/README.md). Start the app without a key and click
**Use demo data** in the sidebar; **Use my API key** switches back once a key
is set.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r app/requirements.txt
python app/app.py                                                  # http://127.0.0.1:8080
python app/merakimap.py vpn --file samples/demo-snapshot.yaml --network '*' --problems
```

## Command-line queries

`app/merakimap.py` uses the same key and the same ingest as the web app and
needs nothing beyond `app/requirements.txt`.

```bash
python app/merakimap.py orgs
python app/merakimap.py networks  --org '*' --network '*' --tag 'branch'
python app/merakimap.py devices   --org Prod --network '*' --problems         # not online
python app/merakimap.py devices   --org Prod --network 'Store*' --type wireless --model 'MR3*'
python app/merakimap.py vlans     --org Prod --network '*' --overlaps         # AutoVPN conflicts
python app/merakimap.py vlans     --org Prod --network '*' --subnet 10.30.1.25
python app/merakimap.py uplinks   --org Prod --network '*' --problems         # failed WANs
python app/merakimap.py vpn       --org '*' --network '*' --problems          # down, one-sided, no hubs
python app/merakimap.py vpn       --org Prod --network '*' --third-party
python app/merakimap.py routes    --org Prod --network '*' --disabled
python app/merakimap.py firewall  --org Prod --network 'Store*' --dst 10.20.1.5 --port 443
python app/merakimap.py neighbors --org Prod --network HQ --non-meraki        # LLDP/CDP
python app/merakimap.py export    --org '*'                                   # everything, one file
python app/merakimap.py vpn --file merakimap-snapshot-20261201-0930.yaml --problems
```

Scope works in two stages: organizations, then networks — picked from the
organization's network list *before* anything per-network is read, so a
firewall question about three branches reads three firewalls, not four
hundred. Leave out `--org` or `--network` on a terminal and it lists the
choices and asks, then prints the flags that skip the questions next time.
Piped or scripted, a missing `--network` means every network. Commands about
the appliance (`vlans`, `uplinks`, `vpn`, `routes`, `firewall`) only offer
networks that have one.

Filters: different flags AND together, a repeated flag ORs, names take
wildcards, case-insensitively. `-o json|yaml|csv` for machines, `--out FILE`
for Excel (UTF-8 with BOM — don't use `>` in Windows PowerShell 5.1, which
writes UTF-16), `--full` to stop long lists being shortened.

| Command | Filters beyond `--name` |
|---|---|
| `networks` | `--tag`, `--type` (has this product) |
| `devices` | `--type`, `--model`, `--status`, `--tag`, `--problems` |
| `vlans` | `--subnet IP\|CIDR`, `--overlaps`, `--in-vpn` |
| `uplinks` | `--status`, `--problems` |
| `vpn` | `--peer`, `--third-party`, `--problems` |
| `routes` | `--subnet`, `--disabled` |
| `firewall` | `--port`, `--src`, `--dst`, `--policy`, `--proto`, `--defaults` |
| `neighbors` (or `links`) | `--device`, `--non-meraki`, `--no-endpoints` (hide phones and hosts) |

### VPN, both sides checked

One row per peer per network: mode, the hubs a spoke is configured to use,
the peer, its reachability as this side sees it, and **OTHER SIDE** —
`present` when the peer lists this network back, `missing` when it doesn't
(a hub serving a spoke that no longer names it, or a half-removed config),
`not visible` when the peer network isn't one this key can read. A spoke with
no hubs gets a row of its own. `--problems` is anything unreachable, missing,
or hubless.

### VLANs and overlaps

`--overlaps` lists subnets that two networks in the same organization both
put into AutoVPN. Overlaps are checked against every network in the
organization — using the VPN status Meraki reports for each, which is one
org-wide call — even when `--network` narrows what's listed. Only one of two
overlapping subnets is routable over AutoVPN; the other site's hosts drop off
the VPN.

### Firewall: rules as written, first match wins

`firewall` lists each network's L3 rules (the MX's outbound rules) in
evaluation order. `--port`, `--src`, `--dst`, `--proto` and `--policy` keep
rules that *cover* the traffic; the first one listed for a network is the one
the MX applies, and a later allow behind an earlier deny never fires.
Meraki's default allow-all is hidden unless `--defaults`.

`--src`/`--dst` match CIDRs and `Any`. Rules written against `VLAN(n).*`,
policy objects or FQDNs can't be judged without more lookups and don't match
an address query — read the table for those.

### Snapshots

`export` saves every organization's networks, devices, uplinks, VPN status and
third-party peers, and every network's VLANs, site-to-site config, static
routes, firewall rules and LLDP/CDP topology, into one YAML file with when it
was taken and by which version. `--file` on any command reads it instead of
the API: same tables, filters and formats, no key. `MERAKI_SNAPSHOT` does the
same for the web app.

- **No secrets.** VPN pre-shared keys and anything named like a secret are
  stripped before they're written anywhere.
- **Status is a moment.** Device status, uplink state and VPN reachability
  are what they were when the snapshot was taken.
- **Plain YAML**, written and read without a YAML library; a hand-edited file
  that breaks the layout is reported with a line number.

## Prerequisites

- Docker and Docker Compose, or Python 3.10+
- A Dashboard API key (Dashboard > My profile > API access) for an admin of
  the organizations to map. **Read-only** org admin is enough and recommended.
- API access enabled on each organization (Organization > Settings >
  Dashboard API access)

## Get it

Meraki Mapper ships as source — there's no published package or container
image. Clone it (`main` is always the latest release):

```bash
git clone https://github.com/aconaway-rens/meraki-mapper.git
cd meraki-mapper
```

Or, without git, download the release tarball (or the zip from the
[releases page](https://github.com/aconaway-rens/meraki-mapper/releases)):

```bash
curl -L https://github.com/aconaway-rens/meraki-mapper/archive/refs/tags/v0.2.0.tar.gz | tar xz
cd meraki-mapper-0.2.0
```

To update a clone later:

```bash
git pull
```

## Quick start

### Directly

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r app/requirements.txt
cp app/.env.example app/.env         # then set MERAKI_DASHBOARD_API_KEY
python app/app.py
```

On Windows (PowerShell):

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r app\requirements.txt
copy app\.env.example app\.env       # then set MERAKI_DASHBOARD_API_KEY
python app\app.py
```

Open http://127.0.0.1:8080. Override the bind with `HOST` / `PORT`.

Every dependency is pure Python, so x64 and ARM (Windows on ARM included)
install the same way — no compiler needed.

No key yet? Start it anyway and click **Use demo data**. To open straight
into a snapshot (the demo or a customer's `merakimap export`), set
`MERAKI_SNAPSHOT` in `app/.env` or the same window before starting:
PowerShell `$env:MERAKI_SNAPSHOT="samples\demo-snapshot.yaml"; python app\app.py`.

### Docker

```bash
cp app/.env.example app/.env         # set MERAKI_DASHBOARD_API_KEY
docker compose up -d --build
```

Open http://localhost:8080.

## Access and exposure

The app has **no sign-in of its own** — every request it serves reads Meraki
as the configured key. Compose binds it to `127.0.0.1` only. To use it on a
remote host, tunnel rather than exposing the port:

```bash
ssh -L 8080:localhost:8080 <host>
```

## Troubleshooting

The sidebar reports whose key resolved on page load. Common causes of trouble:

- **"No Meraki API key"** — `MERAKI_DASHBOARD_API_KEY` isn't set, or `app/.env`
  isn't where the app looks (next to `app.py`).
- **401** — the key is wrong or was revoked (keys are per admin; an admin
  removed from the org takes their key with them).
- **An org shows "(API disabled)"** — turn on Dashboard API access in that
  org's settings.
- **"Couldn't read …" in Problems** — one per-network read failed (a network
  type that lacks the endpoint, or a permission the key's admin lacks); the
  rest of the scan carries on.
- **Slow scans** — expected on big orgs: Meraki's limit is ~10 calls/s per
  org, and per-port LLDP/CDP is one call per device. Lower `MERAKI_MAX_RPS` if other integrations share the org and you see
  429s in the log.
- **Other regions** — set `MERAKI_BASE_URL` (China, Canada, India, FedRAMP).

## Tests

```bash
python -m unittest discover tests
```

No key or network needed: the client is tested against a fake session
(pagination, 429 back-off, redirects that would leak the key, GET-only), and
everything above it against the demo snapshot.

## Project structure

```
.
├── Dockerfile
├── docker-compose.yml
├── app/
│   ├── app.py              # Flask backend
│   ├── meraki_client.py    # GET-only Dashboard API client: throttle, retries, pagination
│   ├── meraki_ingest.py    # Discovery: orgs, networks, devices, uplinks, VPN, VLANs, LLDP/CDP
│   ├── graph_builder.py    # Topology graph model
│   ├── snapshot.py         # Export/playback, library-free YAML
│   ├── merakimap.py        # CLI
│   ├── requirements.txt
│   ├── static/
│   │   ├── app.js          # Frontend (Cytoscape visualization, custom layout)
│   │   └── vendor/         # Vendored JS libraries (see vendor/README.md)
│   └── templates/
│       └── index.html
├── samples/                # Demo snapshot and its generator
└── tests/
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for how the pieces fit.
