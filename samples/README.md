# Demo snapshot

`demo-snapshot.yaml` is a fictional Meraki estate in `merakimap export`
format, for trying the app and CLI without an API key, and for the tests.
`make_demo.py` generates it; edit that and rerun rather than editing the YAML.

```bash
MERAKI_SNAPSHOT=samples/demo-snapshot.yaml python app/app.py
python app/merakimap.py vpn --file samples/demo-snapshot.yaml --network '*' --problems
```

Two organizations. **Example Retail** has two AutoVPN hubs (HQ with an MX250
HA pair, and a Datacenter with IPsec to AWS and Azure), four branch spokes and
a 40-AP warehouse. **Example Labs** has a hub and a Z4 teleworker.

Planted problems, and where each shows up:

| Problem | Diagram | CLI |
|---|---|---|
| Austin's data VLAN `10.30.1.0/24` overlaps Chicago's, both in AutoVPN | amber network border, Problems | `vlans --overlaps` |
| Denver's appliance offline, tunnel to HQ unreachable | red tunnel, dashed red cards | `vpn --problems`, `devices --problems` |
| Datacenter lists Austin as a peer; Austin doesn't list it back | amber tunnel | `vpn --problems` (OTHER SIDE missing) |
| St Louis is a spoke with no hubs | amber network border | `vpn --problems` |
| Austin WAN1 failed, running on cellular | appliance caption | `uplinks --problems` |
| Azure IPsec peer unreachable | red IPsec tunnel | `vpn --third-party` |
| Partner-SFTP peer configured, no network tagged to use it | faded peer | — |
| HQ still lists "Branch Retired", a network the scan can't see | dotted placeholder | `vpn` (OTHER SIDE not visible) |
| Two warehouse APs and an HQ access switch down/alerting | dashed red / amber cards | `devices --problems` |
| Warehouse has 41 devices, over the default render limit | collapsed network | — |

Also: an LLDP link from the warehouse switch to the HQ core across networks,
and two non-Meraki neighbours at HQ (a PBX over LLDP, an ASA over CDP).

Per-port LLDP/CDP finds what the link-layer topology doesn't: a Catalyst
distribution switch on two HQ core ports, a Nexus behind each Datacenter
switch, and an HP closet switch behind St Louis's appliance. IP phones on
the HQ and Chicago switches are listed (`neighbors`, device detail) but not
drawn; `--no-endpoints` hides them.

All addresses are documentation ranges or RFC 1918; serials are made up.
