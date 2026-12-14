/**
 * Frontend for Meraki Mapper.
 *
 * The backend holds the scan; this draws it. Nesting is organization (when
 * several) > network > device. Edges are physical LLDP/CDP links, AutoVPN
 * tunnels between appliances, and IPsec tunnels to non-Meraki peers.
 */

let cy = null;
let drillDownActive = false;

// How many switches, APs and other devices a network may hold before they
// stop being drawn inline. A warehouse with 200 APs is unreadable drawn flat,
// so past this point the network collapses to its appliances and a summary
// you click into. Appliances always stay: tunnels need an end to land on.
const DEFAULT_RENDER_LIMIT = 30;
let renderLimit = DEFAULT_RENDER_LIMIT;
let expandedNetworks = new Set();
// Collapsible cards per network, held aside so a collapsed network can drop
// them from the graph entirely and get them back without a rescan.
let collapsibleByNetwork = {};
// Every edge, kept whole: either end can be collapsed away, so edges are
// re-wired by checking both ends are present.
let allEdges = [];
let deviceTotals = { all: 0, offline: 0 };
let scanWarnings = [];

let allNetworks = [];
let selectedNetworks = new Set();

let allOrgs = [];
let selectedOrgs = new Set();
let scannedOrgs = [];
const ORG_CHOICE_KEY = 'merakiMapper.organizations';

const TYPE_NAMES = {
    appliance: ['appliance', 'appliances'], switch: ['switch', 'switches'],
    wireless: ['AP', 'APs'], camera: ['camera', 'cameras'], sensor: ['sensor', 'sensors'],
    cellularGateway: ['cellular gateway', 'cellular gateways'],
};

function plural(n, kind) {
    const names = TYPE_NAMES[kind] || [kind, kind + 's'];
    return `${n} ${n === 1 ? names[0] : names[1]}`;
}

/** Text for innerHTML. Network and device names are whatever an admin typed. */
function esc(value) {
    return String(value === null || value === undefined ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function showStatus(elementId, message, type = 'info') {
    const el = document.getElementById(elementId);
    el.textContent = message;
    el.className = `status ${type}`;
    el.style.display = 'block';
}

/**
 * Ask the backend what it's reading Meraki with: an API key (and whose), or a
 * snapshot file. Returns whether it has a usable source.
 */
async function checkIdentity() {
    showStatus('authStatus', 'Checking Meraki API key…', 'loading');
    let data = {};
    try {
        const res = await fetch('/api/identity');
        data = await res.json();
        if (!res.ok || !data.authenticated) throw new Error(data.error || 'No Meraki source available');

        const info = document.getElementById('sourceInfo');
        const demo = data.source === 'snapshot' && /demo-snapshot\.yaml$/.test(data.identity || '');
        if (demo) {
            showStatus('authStatus', 'Demo data: a fictional estate (no API calls)', 'success');
            info.textContent = '';
        } else if (data.source === 'snapshot') {
            showStatus('authStatus', `Reading ${data.identity} (no API calls)`, 'success');
            info.textContent = `Taken ${data.taken} by merakimap ${data.version}`;
        } else {
            showStatus('authStatus', `API key of ${data.identity}`, 'success');
            info.textContent = [data.email, data.base_url].filter(Boolean).join(' · ');
        }
        info.style.display = info.textContent ? 'block' : 'none';
        showSourceSwitch(demo ? 'api' : null);
        return true;
    } catch (e) {
        showStatus('authStatus', `No Meraki access: ${e.message}`, 'error');
        showSourceSwitch(data.demo_available ? 'demo' : null);
        return false;
    }
}

/** Offer the other source: the bundled demo when there's no key, the API when on the demo. */
function showSourceSwitch(target) {
    const box = document.getElementById('sourceSwitch');
    const btn = document.getElementById('sourceButton');
    box.style.display = target ? 'block' : 'none';
    if (!target) return;
    btn.dataset.source = target;
    btn.textContent = target === 'demo' ? 'Use demo data' : 'Use my API key';
    document.getElementById('sourceHint').textContent = target === 'demo'
        ? 'Explore the app on a fictional Meraki estate, no key needed.'
        : 'Reads Meraki with the key in app/.env or the environment.';
}

async function switchSource(source) {
    const btn = document.getElementById('sourceButton');
    btn.disabled = true;
    try {
        const res = await fetch('/api/source', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ source: source }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Could not switch');
        // The graph on screen came from the other source.
        resetGraphView();
        scannedOrgs = [];
        document.getElementById('scanStatus').style.display = 'none';
        if (await checkIdentity()) loadOrganizations();
    } catch (e) {
        showStatus('authStatus', `No Meraki access: ${e.message}`, 'error');
    } finally {
        btn.disabled = false;
    }
}

function initializeCytoscape() {
    if (cy) return;
    cy = cytoscape({
        container: document.getElementById('cy'),
        style: topologyStyles(),
        layout: { name: 'preset' },
    });

    // One handler on the core rather than one per selector: events on a
    // child bubble through its compound parents, so a tap on a switch would
    // otherwise also count as a tap on its network.
    cy.on('tap', function(evt) {
        const t = evt.target;
        if (t === cy) {
            if (drillDownActive) backToOverview();
            hideSelection();
            return;
        }
        if (t.isEdge()) { showEdgeDetail(t); return; }
        const type = t.data('type');
        if (type === 'network') {
            if (t.data('external')) showNodeDetail(t);
            else drillDownToNetwork(t);
        } else if (type === 'device' || type === 'neighbor' || type === 'vpn_peer') {
            showNodeDetail(t);
        }
    });
}

function topologyStyles() {
    const productColor = {
        appliance: '#155e75', switch: '#2f6fb0', wireless: '#2d9a5a',
        camera: '#8e44ad', sensor: '#6b7280', cellularGateway: '#6b7280',
    };
    return [
        {
            selector: 'node',
            style: {
                'label': 'data(label)', 'font-size': 10, 'color': '#333',
                'text-valign': 'center', 'text-halign': 'center',
            }
        },
        {
            selector: 'node[type="organization"]',
            style: {
                'shape': 'roundrectangle', 'background-color': '#fbfaf5',
                'border-color': '#5c5c5c', 'border-width': 3,
                'text-valign': 'top', 'text-margin-y': -10,
                'font-size': 15, 'font-weight': 'bold', 'padding': '40px',
                'background-opacity': 0.6, 'text-wrap': 'wrap',
            }
        },
        {
            selector: 'node[type="network"]',
            style: {
                'label': networkLabel,
                'shape': 'roundrectangle', 'background-color': '#e8f5ec',
                'border-color': '#1f6f43', 'border-width': 2, 'border-style': 'dashed',
                'text-valign': 'top', 'text-margin-y': -8,
                'font-size': 11, 'font-weight': 'bold', 'color': '#1f6f43',
                'padding': '22px', 'background-opacity': 0.45,
                'text-wrap': 'wrap', 'text-max-width': '260px',
                'width': 210, 'height': 70,
            }
        },
        // Collapsed or empty: a plain box with its caption inside.
        {
            selector: 'node[type="network"]:childless',
            style: {
                'text-valign': 'center', 'text-margin-y': 0, 'font-weight': 'normal',
                'background-opacity': 1, 'font-size': 10,
            }
        },
        {
            selector: 'node[type="network"][?collapsed]',
            style: { 'background-color': '#b7dcc4', 'width': 230, 'height': 86 }
        },
        {
            selector: 'node[type="network"][?has_problems]',
            style: { 'border-color': '#c77700', 'border-width': 3, 'border-style': 'solid' }
        },
        {
            selector: 'node[type="network"][?external]',
            style: {
                'width': 190, 'height': 56, 'border-style': 'dotted',
                'border-color': '#7a8a99', 'background-color': '#eef1f4',
                'background-opacity': 1, 'color': '#4a5a6a', 'font-weight': 'normal',
            }
        },
        {
            selector: 'node[type="device"]',
            style: {
                'shape': 'roundrectangle', 'width': 170, 'height': 64,
                'background-color': function(ele) {
                    return productColor[ele.data('product_type')] || '#6b7280';
                },
                'border-width': 1, 'border-color': '#0b3a4a',
                'font-size': 9, 'color': '#fff', 'text-wrap': 'wrap', 'text-max-width': '160px',
            }
        },
        { selector: 'node[type="device"][tier = 0]', style: { 'height': 84 } },
        {
            selector: 'node[type="device"][status="alerting"]',
            style: { 'border-color': '#e3a008', 'border-width': 4 }
        },
        {
            selector: 'node[type="device"][status="offline"]',
            style: {
                'border-color': '#d13438', 'border-width': 4, 'border-style': 'dashed',
                'background-opacity': 0.55, 'color': '#222',
            }
        },
        {
            selector: 'node[type="device"][status="dormant"]',
            style: { 'border-color': '#9ca3af', 'border-width': 3, 'border-style': 'dotted', 'background-opacity': 0.5 }
        },
        {
            selector: 'node[type="neighbor"]',
            style: {
                'shape': 'roundrectangle', 'width': 170, 'height': 56,
                'background-color': '#ffffff', 'border-color': '#6b7280',
                'border-width': 2, 'border-style': 'dotted',
                'font-size': 9, 'color': '#374151', 'text-wrap': 'wrap', 'text-max-width': '160px',
            }
        },
        {
            selector: 'node[type="peer_group"]',
            style: {
                'shape': 'roundrectangle', 'background-color': '#f3f4f6',
                'border-color': '#6b7280', 'border-width': 2, 'border-style': 'dashed',
                'text-valign': 'top', 'text-margin-y': -8, 'font-size': 11,
                'font-weight': 'bold', 'color': '#4b5563', 'padding': '20px',
                'background-opacity': 0.5,
            }
        },
        {
            selector: 'node[type="vpn_peer"]',
            style: {
                'shape': 'roundrectangle', 'width': 170, 'height': 58,
                'background-color': '#4b5563', 'border-width': 1, 'border-color': '#1f2937',
                'font-size': 9, 'color': '#fff', 'text-wrap': 'wrap', 'text-max-width': '160px',
            }
        },
        // Configured but no appliance uses it — network tags match nothing.
        {
            selector: 'node[type="vpn_peer"][?unused]',
            style: { 'background-opacity': 0.45, 'border-style': 'dashed', 'color': '#222' }
        },
        {
            selector: 'edge',
            style: {
                'line-color': '#999', 'width': 2, 'curve-style': 'bezier',
                'target-arrow-shape': 'none',
            }
        },
        {
            selector: 'edge[type="link"]',
            style: {
                'line-color': '#7a7a7a', 'width': 2,
                'label': 'data(label)', 'font-size': 7, 'color': '#555',
                'text-rotation': 'autorotate', 'text-background-color': '#fafafa',
                'text-background-opacity': 0.85, 'text-background-padding': 1,
            }
        },
        {
            selector: 'edge[type="autovpn"]',
            style: {
                'line-color': '#107c10', 'target-arrow-color': '#107c10',
                'target-arrow-shape': 'triangle', 'line-style': 'dashed', 'width': 3,
                'label': 'data(label)', 'font-size': 8, 'color': '#107c10',
                'text-rotation': 'autorotate', 'text-background-color': '#fafafa',
                'text-background-opacity': 0.85, 'text-background-padding': 1,
            }
        },
        {
            selector: 'edge[type="autovpn"][?hub_mesh]',
            style: { 'source-arrow-shape': 'triangle', 'source-arrow-color': '#107c10' }
        },
        {
            selector: 'edge[type="autovpn"][state="one_sided"], edge[type="autovpn"][state="unknown"]',
            style: { 'line-color': '#c77700', 'target-arrow-color': '#c77700', 'source-arrow-color': '#c77700', 'color': '#c77700' }
        },
        {
            selector: 'edge[type="third_party_vpn"]',
            style: {
                'line-color': '#6d28d9', 'line-style': 'dotted', 'width': 3,
                'target-arrow-shape': 'triangle', 'target-arrow-color': '#6d28d9',
                'label': 'data(label)', 'font-size': 8, 'color': '#6d28d9',
                'text-rotation': 'autorotate', 'text-background-color': '#fafafa',
                'text-background-opacity': 0.85, 'text-background-padding': 1,
            }
        },
        // Down, whichever kind of tunnel. Last of the edge rules so it wins.
        {
            selector: 'edge[state="down"]',
            style: { 'line-color': '#d13438', 'target-arrow-color': '#d13438', 'source-arrow-color': '#d13438', 'color': '#d13438' }
        },
        {
            selector: ':selected',
            style: { 'border-color': '#ff6b6b', 'border-width': 3, 'line-color': '#ff6b6b', 'target-arrow-color': '#ff6b6b' }
        },
    ];
}

/**
 * Network caption: name, VPN role, and — collapsed — what it's hiding.
 */
function networkLabel(ele) {
    const d = ele.data();
    if (d.external) return d.label;
    let text = d.label;
    const problems = (d.problems || []).length;
    if (d.collapsed) {
        const parts = Object.keys(d.type_counts || {})
            .filter(function(k) { return k !== 'appliance'; })
            .map(function(k) { return plural(d.type_counts[k], k); });
        if (parts.length) text += `\n${parts.join(' · ')}`;
    }
    if (d.offline_count) text += `\n${d.offline_count} offline or alerting`;
    if (problems) text += `\n⚠ ${problems} problem${problems === 1 ? '' : 's'}`;
    if (d.collapsed) text += '\nclick to expand';
    return text;
}

// --------------------------------------------------------- organizations ---

async function loadOrganizations() {
    const list = document.getElementById('orgList');
    list.innerHTML = '<div class="pick-empty">Loading…</div>';
    showStatus('orgStatus', 'Loading organizations…', 'loading');
    try {
        const res = await fetch('/api/organizations');
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Failed to load organizations');

        allOrgs = data.organizations.slice().sort(function(a, b) { return a.name.localeCompare(b.name); });

        let remembered = [];
        try {
            remembered = JSON.parse(localStorage.getItem(ORG_CHOICE_KEY) || '[]');
        } catch (e) { remembered = []; }
        const known = new Set(allOrgs.map(function(o) { return o.id; }));
        selectedOrgs = new Set(remembered.filter(function(id) { return known.has(id); }));
        if (selectedOrgs.size === 0 && allOrgs.length === 1) selectedOrgs.add(allOrgs[0].id);

        document.getElementById('orgSearch').value = '';
        renderOrgList();
        showStatus('orgStatus', `Loaded ${allOrgs.length} organization${allOrgs.length === 1 ? '' : 's'}`, 'success');
    } catch (e) {
        list.innerHTML = '<div class="pick-empty">Unavailable</div>';
        showStatus('orgStatus', `Error: ${e.message}`, 'error');
    }
}

function listedOrgs() {
    const q = document.getElementById('orgSearch').value.trim().toLowerCase();
    if (!q) return allOrgs;
    return allOrgs.filter(function(o) { return o.name.toLowerCase().includes(q) || o.id.includes(q); });
}

function renderOrgList() {
    const list = document.getElementById('orgList');
    const shown = listedOrgs();
    list.innerHTML = '';
    if (shown.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'pick-empty';
        empty.textContent = allOrgs.length ? 'No organizations match' : 'This key sees no organizations';
        list.appendChild(empty);
    }
    shown.forEach(function(org) {
        const label = document.createElement('label');
        label.className = 'pick-item' + (org.api_enabled ? '' : ' disabled-org');
        label.title = `${org.name}\n${org.id}${org.region ? '\n' + org.region : ''}`;
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.checked = selectedOrgs.has(org.id);
        box.addEventListener('change', function() {
            if (box.checked) selectedOrgs.add(org.id); else selectedOrgs.delete(org.id);
            updateScanButton();
        });
        label.appendChild(box);
        label.appendChild(document.createTextNode(org.api_enabled ? org.name : `${org.name} (API disabled)`));
        list.appendChild(label);
    });
    updateScanButton();
}

/** Select-all skips orgs with API access off; tick one by hand to try anyway. */
function setListedOrgs(selected) {
    listedOrgs().forEach(function(org) {
        if (!selected) selectedOrgs.delete(org.id);
        else if (org.api_enabled) selectedOrgs.add(org.id);
    });
    renderOrgList();
}

function updateScanButton() {
    const n = selectedOrgs.size;
    document.getElementById('scanBtn').textContent = n > 1 ? `Scan ${n} Organizations` : 'Scan';
}

function orgName(id) {
    const org = allOrgs.find(function(o) { return o.id === id; });
    return org ? org.name : id;
}

async function scanOrganizations() {
    const ids = allOrgs.filter(function(o) { return selectedOrgs.has(o.id); }).map(function(o) { return o.id; });
    if (ids.length === 0) {
        showStatus('scanStatus', 'Tick at least one organization', 'error');
        return;
    }
    try { localStorage.setItem(ORG_CHOICE_KEY, JSON.stringify(ids)); } catch (e) { /* private window */ }

    const btn = document.getElementById('scanBtn');
    btn.disabled = true;
    showStatus('scanStatus',
        ids.length > 1 ? `Scanning ${ids.length} organizations…` : 'Scanning… large organizations take a minute (rate limit: ~10 calls/s)',
        'loading');
    try {
        const res = await fetch('/api/scan', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ org_ids: ids }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Scan failed');

        scannedOrgs = data.org_ids || ids;
        let msg = `Scan complete: ${data.nodes_count} nodes, ${data.edges_count} edges`;
        const skipped = data.skipped || [];
        if (skipped.length) {
            msg += ` — skipped ${skipped.map(function(s) { return `${s.name} (${s.error})`; }).join('; ')}`;
        }
        if ((data.warnings || []).length) msg += ` — ${data.warnings.length} read(s) failed, see Problems`;
        showStatus('scanStatus', msg, skipped.length || (data.warnings || []).length ? 'info' : 'success');
        await renderGraph();
    } catch (e) {
        showStatus('scanStatus', `Scan error: ${e.message}`, 'error');
    } finally {
        btn.disabled = false;
    }
}

async function renderGraph() {
    try {
        initializeCytoscape();
        const res = await fetch('/api/graph');
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Failed to fetch graph');

        scanWarnings = data.warnings || [];
        if (drillDownActive) backToOverview();
        hideSelection();
        expandedNetworks.clear();

        cy.elements().remove();
        cy.add(data.graph.elements);
        indexElements(data.graph.elements);

        populateNetworkFilter();
        applyNetworkFilter();

        const names = scannedOrgs.map(orgName);
        document.getElementById('diagramTitle').textContent = names.length > 1
            ? `Topology for ${names.length} organizations` : `Topology for ${names[0] || 'organization'}`;
        document.getElementById('infoOrgs').textContent = names.join(', ');
        ['graphInfo', 'limitSection', 'exportSection'].forEach(function(id) {
            document.getElementById(id).style.display = 'block';
        });
        renderProblems();
        reportCollapsed();
    } catch (e) {
        showStatus('scanStatus', `Render error: ${e.message}`, 'error');
    }
}

/**
 * Hold the collapsible cards of each network aside, and every edge, so
 * collapsing can remove them and expanding can put them back.
 */
function indexElements(elements) {
    collapsibleByNetwork = {};
    allEdges = [];
    deviceTotals = { all: 0, offline: 0 };
    elements.forEach(function(el) {
        const d = el.data;
        if (d.source) { allEdges.push(el); return; }
        if (d.type === 'device') {
            deviceTotals.all += 1;
            if (d.status === 'offline' || d.status === 'alerting') deviceTotals.offline += 1;
        }
        if (d.collapsible && d.parent) {
            (collapsibleByNetwork[d.parent] = collapsibleByNetwork[d.parent] || []).push(el);
        }
    });
    cy.nodes('[type="network"]').forEach(function(net) {
        net.data('collapsible_count', (collapsibleByNetwork[net.id()] || []).length);
        net.data('has_problems', (net.data('problems') || []).length > 0);
    });
}

// ----------------------------------------------------------------- layout ---

/**
 * Lay out the topology by hand.
 *
 * Inside each organization: the non-Meraki VPN peers on top, AutoVPN hubs in
 * a row beneath them, then every other network in a grid — so spoke tunnels
 * fan up to the hubs rather than cutting across boxes. Inside each network,
 * devices sit in tiers from the edge in: appliances, switches, APs, cameras
 * and sensors, then the non-Meraki neighbours LLDP/CDP found.
 *
 * Only leaf nodes are positioned. Cytoscape sizes a compound from its
 * children, so each container is measured after its contents land.
 */
function layoutTopology(topNodes) {
    const ORG_GAP = 160, ORG_PAD = 60;
    const NET_GAP_X = 70, NET_GAP_Y = 90;
    const NET_PAD = 26, NET_TITLE_H = 34;
    const CARD_W = 170, CARD_GAP = 18, TIER_GAP = 46, MAX_PER_ROW = 8;
    const PEER_ROW_GAP = 110, HUB_ROW_GAP = 110;

    const orgs = topNodes.filter('[type="organization"]');
    if (orgs.length > 0) {
        let x = 0;
        orgs.forEach(function(org) {
            const size = layoutLevel(org.children(':visible'), x + ORG_PAD, ORG_PAD);
            const box = alignAndMeasure(org, x, 0);
            x += Math.max(size.w, box.w) + ORG_GAP;
        });
    } else {
        layoutLevel(topNodes, 0, 0);
    }

    function layoutLevel(nodes, x, y) {
        const groups = nodes.filter('[type="peer_group"]');
        const networks = nodes.filter('[type="network"]');
        const hubs = networks.filter(function(n) { return n.data('vpn_mode') === 'hub' && !n.data('external'); });
        const rest = networks.difference(hubs).sort(function(a, b) {
            const ext = (a.data('external') ? 1 : 0) - (b.data('external') ? 1 : 0);
            return ext || a.data('name').localeCompare(b.data('name'));
        });

        let top = y;
        let widest = 0;
        const bands = [];

        // With hubs, the peer box rides at the end of the hub row, beside
        // the datacenter appliances its tunnels come from. Without, on top.
        if (groups.length && !hubs.length) {
            let gx = x, h = 0;
            groups.forEach(function(g) {
                const s = layoutPeerGroup(g, gx, top);
                gx += s.w + NET_GAP_X; h = Math.max(h, s.h);
            });
            bands.push({ eles: groups, w: gx - NET_GAP_X - x });
            widest = Math.max(widest, gx - NET_GAP_X - x);
            top += h + PEER_ROW_GAP;
        }
        if (hubs.length) {
            // Hubs with spokes beneath are drawn edge-down — appliance at
            // the bottom of the box, facing the spokes — so spoke tunnels
            // land on it without crossing the hub's switches and APs.
            const flip = rest.length > 0;
            const r = layoutRow(hubs.toArray().concat(groups.toArray()), x, top, flip);
            bands.push({ eles: hubs.union(groups), w: r.w });
            widest = Math.max(widest, r.w);
            top += r.h + HUB_ROW_GAP;
        }
        if (rest.length) {
            const items = rest.toArray();
            const cols = Math.max(Math.ceil(Math.sqrt(items.length)), Math.min(items.length, 3));
            for (let i = 0; i < items.length; i += cols) {
                const r = layoutRow(items.slice(i, i + cols), x, top);
                widest = Math.max(widest, r.w);
                top += r.h + NET_GAP_Y;
            }
            top -= NET_GAP_Y;
        } else if (bands.length) {
            top -= hubs.length ? HUB_ROW_GAP : PEER_ROW_GAP;
        }
        // Centre the peer and hub bands over everything beneath them.
        bands.forEach(function(band) {
            const dx = Math.max((widest - band.w) / 2, 0);
            band.eles.forEach(function(n) { shiftBy(n, dx, 0); });
        });
        return { w: widest, h: top - y };
    }

    function layoutRow(items, x, y, flip) {
        let cx = x, h = 0;
        items.forEach(function(n) {
            const s = n.data('type') === 'peer_group'
                ? layoutPeerGroup(n, cx, y)
                : layoutNetwork(n, cx, y, flip && n.data('vpn_mode') === 'hub');
            cx += s.w + NET_GAP_X;
            h = Math.max(h, s.h);
        });
        return { w: cx - NET_GAP_X - x, h: h };
    }

    function layoutPeerGroup(group, x, y) {
        const peers = group.children(':visible').toArray();
        peers.forEach(function(p, i) {
            p.position({ x: x + NET_PAD + i * (CARD_W + CARD_GAP) + CARD_W / 2, y: y + NET_TITLE_H + 30 });
        });
        return alignAndMeasure(group, x, y);
    }

    /**
     * Devices in rows from the edge of the network inward.
     *
     * Product tier decides first (appliances, switches, APs, cameras and
     * sensors, neighbours). Within a tier, LLDP hop distance from the tier
     * above splits it again, so a core switch sits over the access switches
     * hanging off it. Each row is then ordered by where its links land in the
     * rows already placed, which uncrosses most of the lines.
     */
    function layoutNetwork(net, x, y, flip) {
        const cards = net.children(':visible');
        if (cards.length === 0) return alignAndMeasure(net, x, y);

        const groups = networkRows(cards);
        if (flip) groups.reverse();

        // Order each row against the rows before it. Positions here are
        // provisional, centred on zero the way the rows will be centred in
        // the band, so a short row's barycentres compare with a long one's.
        const placedX = {};
        const step = CARD_W + CARD_GAP;
        const ordered = groups.map(function(group) {
            const scored = group.map(function(c, i) {
                const xs = c.connectedEdges('[type="link"]').connectedNodes()
                    .filter(function(n) { return n.id() !== c.id() && placedX[n.id()] !== undefined; })
                    .map(function(n) { return placedX[n.id()]; });
                return { c: c, i: i, bary: xs.length ? xs.reduce(function(a, b) { return a + b; }, 0) / xs.length : null };
            });
            scored.sort(function(a, b) {
                if (a.bary === null && b.bary === null) return a.i - b.i;
                if (a.bary === null) return 1;
                if (b.bary === null) return -1;
                return a.bary - b.bary || a.i - b.i;
            });
            const list = scored.map(function(s) { return s.c; });
            list.forEach(function(c, i) {
                const start = i - (i % MAX_PER_ROW);
                const len = Math.min(MAX_PER_ROW, list.length - start);
                placedX[c.id()] = ((i - start) - (len - 1) / 2) * step;
            });
            return list;
        });

        const chunks = [];
        ordered.forEach(function(list) {
            for (let i = 0; i < list.length; i += MAX_PER_ROW) {
                chunks.push({ cards: list.slice(i, i + MAX_PER_ROW), last: i + MAX_PER_ROW >= list.length });
            }
        });
        const rowWidth = function(r) { return r.cards.length * CARD_W + (r.cards.length - 1) * CARD_GAP; };
        const widest = chunks.reduce(function(m, r) { return Math.max(m, rowWidth(r)); }, 0);

        let cursorY = y + NET_TITLE_H;
        chunks.forEach(function(r) {
            const h = r.cards.reduce(function(m, c) { return Math.max(m, c.height()); }, 0);
            let cx = x + NET_PAD + (widest - rowWidth(r)) / 2;
            r.cards.forEach(function(c) {
                c.position({ x: cx + CARD_W / 2, y: cursorY + h / 2 });
                cx += CARD_W + CARD_GAP;
            });
            cursorY += h + (r.last ? TIER_GAP : CARD_GAP);
        });
        return alignAndMeasure(net, x, y);
    }

    /** Group a network's cards into rows: by tier, then LLDP depth within it. */
    function networkRows(cards) {
        const byTier = {};
        cards.forEach(function(c) {
            const t = c.data('tier');
            (byTier[t] = byTier[t] || []).push(c);
        });
        const placed = new Set();
        const rows = [];
        Object.keys(byTier).map(Number).sort(function(a, b) { return a - b; }).forEach(function(t) {
            const group = byTier[t];
            const inGroup = new Set(group.map(function(c) { return c.id(); }));
            const peersOf = function(c) {
                return c.connectedEdges('[type="link"]').connectedNodes().filter(function(n) { return n.id() !== c.id(); });
            };
            const depth = {};
            const queue = [];
            group.forEach(function(c) {
                if (peersOf(c).some(function(n) { return placed.has(n.id()); })) {
                    depth[c.id()] = 0;
                    queue.push(c);
                }
            });
            for (let i = 0; i < queue.length; i++) {
                peersOf(queue[i]).forEach(function(n) {
                    if (inGroup.has(n.id()) && depth[n.id()] === undefined) {
                        depth[n.id()] = depth[queue[i].id()] + 1;
                        queue.push(n);
                    }
                });
            }
            const levels = {};
            group.forEach(function(c) {
                const d = depth[c.id()] === undefined ? 0 : depth[c.id()];
                (levels[d] = levels[d] || []).push(c);
            });
            Object.keys(levels).map(Number).sort(function(a, b) { return a - b; }).forEach(function(d) {
                rows.push(levels[d]);
            });
            group.forEach(function(c) { placed.add(c.id()); });
        });
        return rows;
    }

    /**
     * Move a container so its top-left corner sits at (x, y), then report its
     * size. Padding and caption overhang would otherwise accumulate and let
     * neighbours touch.
     */
    function alignAndMeasure(ele, x, y) {
        let bb = ele.boundingBox();
        shiftBy(ele, x - bb.x1, y - bb.y1);
        bb = ele.boundingBox();
        return { w: bb.w, h: bb.h };
    }
}

/** Move a node and everything inside it, by moving the leaves underneath. */
function shiftBy(ele, dx, dy) {
    if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) return;
    const movable = ele.isChildless() ? ele : ele.descendants().filter(function(n) { return n.isChildless(); });
    movable.forEach(function(n) {
        const p = n.position();
        n.position({ x: p.x + dx, y: p.y + dy });
    });
}

function layoutVisible() {
    const orgs = cy.nodes('[type="organization"]:visible');
    const top = orgs.length > 0 ? orgs : cy.nodes(':visible').filter(function(n) { return n.isOrphan(); });
    if (top.length > 0) layoutTopology(top);
}

// ---------------------------------------------------------- network filter ---

function populateNetworkFilter() {
    const multi = cy.nodes('[type="organization"]').length > 0;
    allNetworks = cy.nodes('[type="network"]').map(function(net) {
        let label = net.data('name');
        if (multi && net.data('org_name')) label += ` · ${net.data('org_name')}`;
        if (net.data('external')) label += ' (not scanned)';
        return { id: net.id(), label: label, search: (label + ' ' + (net.data('tags') || []).join(' ')).toLowerCase() };
    }).sort(function(a, b) { return a.label.localeCompare(b.label); });
    selectedNetworks = new Set(allNetworks.map(function(n) { return n.id; }));
    document.getElementById('netSearch').value = '';
    document.getElementById('netFilterSection').style.display = allNetworks.length ? 'block' : 'none';
    renderNetworkList();
}

function listedNetworks() {
    const q = document.getElementById('netSearch').value.trim().toLowerCase();
    if (!q) return allNetworks;
    return allNetworks.filter(function(n) { return n.search.includes(q); });
}

function renderNetworkList() {
    const list = document.getElementById('netList');
    const shown = listedNetworks();
    list.innerHTML = '';
    if (shown.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'pick-empty';
        empty.textContent = allNetworks.length ? 'No networks match' : 'No networks in this scan';
        list.appendChild(empty);
        return;
    }
    shown.forEach(function(net) {
        const label = document.createElement('label');
        label.className = 'pick-item';
        label.title = net.label;
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.checked = selectedNetworks.has(net.id);
        box.addEventListener('change', function() {
            if (box.checked) selectedNetworks.add(net.id); else selectedNetworks.delete(net.id);
            applyNetworkFilter();
        });
        label.appendChild(box);
        label.appendChild(document.createTextNode(net.label));
        list.appendChild(label);
    });
}

/** Acts on what the list is showing, so search + Select All isolates a family. */
function setListedNetworks(selected) {
    listedNetworks().forEach(function(n) {
        if (selected) selectedNetworks.add(n.id); else selectedNetworks.delete(n.id);
    });
    renderNetworkList();
    applyNetworkFilter();
}

/**
 * Show only the selected networks, then re-pack and re-fit. Display-only:
 * the scan stays in memory, so toggling never calls Meraki again.
 */
function applyNetworkFilter() {
    if (!cy) return;
    if (drillDownActive) backToOverview();
    applyVisibility();
    layoutVisible();
    if (cy.nodes(':visible').length > 0) cy.fit(cy.elements(':visible'), 50);
    updateGraphInfo();

    const shownCount = cy.nodes('[type="network"]:visible').length;
    const cutVpn = cy.edges('[type="autovpn"]').length - cy.edges('[type="autovpn"]:visible').length;
    if (shownCount === 0) {
        showStatus('netStatus', 'No networks selected', 'error');
    } else {
        let msg = `Showing ${shownCount} of ${allNetworks.length} networks`;
        if (cutVpn > 0) msg += ` — ${cutVpn} AutoVPN tunnel${cutVpn === 1 ? '' : 's'} to hidden networks`;
        showStatus('netStatus', msg, shownCount === allNetworks.length ? 'success' : 'info');
    }
}

function applyVisibility() {
    cy.nodes('[type="network"]').forEach(function(net) {
        net.data('collapsed', isNetworkCollapsed(net));
    });
    syncCollapsed();

    cy.nodes('[type="network"]').forEach(function(net) {
        const show = selectedNetworks.has(net.id()) ? 'element' : 'none';
        net.style('display', show);
        net.descendants().style('display', show);
    });
    // An org (and its VPN peer box) shows while any of its networks does.
    cy.nodes('[type="organization"]').forEach(function(org) {
        const any = org.children('[type="network"]').some(function(n) { return selectedNetworks.has(n.id()); });
        org.style('display', any ? 'element' : 'none');
        org.children('[type="peer_group"]').forEach(function(g) {
            g.style('display', any ? 'element' : 'none');
            g.descendants().style('display', any ? 'element' : 'none');
        });
    });
}

/**
 * Add or remove each network's collapsible cards to match the decision.
 * Removed rather than hidden: Cytoscape sizes a compound from its children,
 * and display:none children leave a stub the layout can't measure.
 */
function syncCollapsed() {
    cy.nodes('[type="network"]').forEach(function(net) {
        const draw = !isNetworkCollapsed(net);
        const present = net.children('[?collapsible]').length > 0;
        if (draw && !present) {
            const cards = collapsibleByNetwork[net.id()] || [];
            cy.add(cards.map(function(c) { return { data: Object.assign({}, c.data) }; }));
        } else if (!draw && present) {
            net.children('[?collapsible]').remove();
        }
    });
    const missing = allEdges.filter(function(e) {
        return cy.getElementById(e.data.id).length === 0 &&
            cy.getElementById(e.data.source).length > 0 &&
            cy.getElementById(e.data.target).length > 0;
    });
    if (missing.length) cy.add(missing.map(function(e) { return { data: Object.assign({}, e.data) }; }));
}

function isNetworkCollapsed(net) {
    if (!net || net.length === 0 || net.data('external')) return false;
    if (expandedNetworks.has(net.id())) return false;
    return (net.data('collapsible_count') || 0) > renderLimit;
}

function setRenderLimit(value) {
    const parsed = parseInt(value, 10);
    renderLimit = (isNaN(parsed) || parsed < 0) ? DEFAULT_RENDER_LIMIT : parsed;
    if (!cy || cy.elements().length === 0) return;
    if (drillDownActive) backToOverview();
    expandedNetworks.clear();
    applyVisibility();
    layoutVisible();
    cy.fit(cy.elements(':visible'), 50);
    updateGraphInfo();
    reportCollapsed();
}

function reportCollapsed() {
    const collapsed = cy.nodes('[type="network"][?collapsed]:visible');
    if (collapsed.length === 0) {
        showStatus('limitStatus', 'Drawing every device', 'success');
        return;
    }
    const hidden = collapsed.reduce(function(s, n) { return s + (n.data('collapsible_count') || 0); }, 0);
    showStatus('limitStatus',
        `${collapsed.length} network${collapsed.length === 1 ? '' : 's'} collapsed (${hidden} devices) — click one to drill in`,
        'info');
}

function updateGraphInfo() {
    const nets = cy.nodes('[type="network"]');
    document.getElementById('infoNets').textContent =
        `${cy.nodes('[type="network"]:visible').length} of ${nets.length} shown`;
    const drawn = cy.nodes('[type="device"]:visible').length;
    let devices = drawn === deviceTotals.all ? String(deviceTotals.all) : `${drawn} of ${deviceTotals.all} drawn`;
    if (deviceTotals.offline) devices += ` · ${deviceTotals.offline} offline or alerting`;
    document.getElementById('infoDevices').textContent = devices;
    const vpn = allEdges.filter(function(e) { return e.data.type === 'autovpn'; });
    const down = vpn.filter(function(e) { return e.data.state !== 'up'; }).length;
    document.getElementById('infoVpn').textContent = `${vpn.length}${down ? ` · ${down} not healthy` : ''}`;
    document.getElementById('infoElements').textContent =
        `${cy.nodes(':visible').length} / ${cy.edges(':visible').length}`;
}

// --------------------------------------------------------------- problems ---

/**
 * Everything the scan found wrong, in one list. Each entry that belongs to a
 * network drills into it on click.
 */
function renderProblems() {
    const items = [];
    cy.nodes('[type="network"]').forEach(function(net) {
        (net.data('problems') || []).forEach(function(p) {
            items.push({ cls: 'warn', text: `${net.data('name')}: ${p}`, net: net.id() });
        });
    });
    // An overlap is reported by both networks; list it once.
    const seenOverlaps = new Set();
    for (let i = items.length - 1; i >= 0; i--) {
        const m = items[i].text.match(/^(.*): VPN subnet (\S+) overlaps (.*) (\S+)$/);
        if (!m) continue;
        const key = [m[1] + ' ' + m[2], m[3] + ' ' + m[4]].sort().join('|');
        if (seenOverlaps.has(key)) items.splice(i, 1); else seenOverlaps.add(key);
    }
    allEdges.forEach(function(e) {
        const d = e.data;
        if (d.type === 'autovpn' && d.state !== 'up') {
            const sides = (d.sides || []).map(function(s) { return `${s.network} says ${s.reachability}`; }).join(', ');
            items.push({ cls: d.state === 'down' ? '' : 'warn', text: `${d.label}: ${sides}`, net: networkOf(d.source) });
        } else if (d.type === 'third_party_vpn' && d.state !== 'up') {
            const peer = cy.getElementById(d.target);
            items.push({ cls: '', text: `IPsec to ${peer.data('name')} ${d.reachability}`, net: networkOf(d.source) });
        }
    });
    const offline = {};
    cy.nodes('[type="device"]').forEach(function(dev) {
        if (dev.data('status') === 'offline' || dev.data('status') === 'alerting') {
            const net = dev.parent();
            const key = net.id();
            offline[key] = offline[key] || { name: net.data('name'), list: [] };
            offline[key].list.push(`${dev.data('name')} ${dev.data('status')}`);
        }
        (dev.data('uplinks') || []).forEach(function(u) {
            if (u.status === 'failed') {
                items.push({ cls: '', text: `${dev.parent().data('name')}: ${dev.data('name')} ${u.interface} failed`, net: dev.parent().id() });
            }
        });
    });
    // Offline devices are only in the graph for networks that aren't
    // collapsed; a collapsed network's list comes from the held-aside cards.
    Object.keys(collapsibleByNetwork).forEach(function(netId) {
        if (cy.getElementById(netId).children('[?collapsible]').length) return;
        collapsibleByNetwork[netId].forEach(function(c) {
            if (c.data.status === 'offline' || c.data.status === 'alerting') {
                offline[netId] = offline[netId] || { name: cy.getElementById(netId).data('name'), list: [] };
                offline[netId].list.push(`${c.data.name} ${c.data.status}`);
            }
        });
    });
    Object.keys(offline).forEach(function(netId) {
        const o = offline[netId];
        const shown = o.list.slice(0, 3).join(', ') + (o.list.length > 3 ? ` +${o.list.length - 3} more` : '');
        items.push({ cls: 'warn', text: `${o.name}: ${shown}`, net: netId });
    });
    cy.nodes('[type="vpn_peer"][?unused]').forEach(function(p) {
        items.push({ cls: 'note', text: `IPsec peer ${p.data('name')} is configured but no appliance uses it` });
    });
    scanWarnings.forEach(function(w) { items.push({ cls: 'note', text: `Couldn't read ${w}` }); });

    const list = document.getElementById('problemList');
    list.innerHTML = '';
    if (items.length === 0) {
        const li = document.createElement('li');
        li.className = 'note';
        li.textContent = 'Nothing found wrong';
        list.appendChild(li);
    }
    items.forEach(function(item) {
        const li = document.createElement('li');
        li.className = item.cls;
        li.textContent = item.text;
        if (item.net) {
            li.title = 'Click to drill into this network';
            li.addEventListener('click', function() {
                const net = cy.getElementById(item.net);
                if (net.length && !net.data('external')) {
                    if (!selectedNetworks.has(item.net)) {
                        selectedNetworks.add(item.net);
                        renderNetworkList();
                        applyNetworkFilter();
                    }
                    if (drillDownActive) backToOverview();
                    drillDownToNetwork(net);
                }
            });
        }
        list.appendChild(li);
    });
    document.getElementById('problemSection').style.display = 'block';
}

function networkOf(nodeId) {
    const node = cy.getElementById(nodeId);
    if (node.length === 0) return null;
    if (node.data('type') === 'network') return node.id();
    const net = node.ancestors('[type="network"]');
    return net.length ? net.id() : null;
}

// ------------------------------------------------------------- drill-down ---

/**
 * Drill into a network: expand it, dim everything else except what its
 * devices connect to, and fill the sidebar from the scan in memory.
 */
function drillDownToNetwork(net) {
    if (drillDownActive) return;
    drillDownActive = true;

    expandedNetworks.add(net.id());
    applyVisibility();
    layoutVisible();
    // Re-read: expanding re-adds the cards, and the old reference is stale
    // only for its children, but take the live node to be safe.
    net = cy.getElementById(net.id());

    const linked = net.descendants().neighborhood('node');
    const keep = net.union(net.ancestors()).union(net.descendants())
        .union(linked).union(linked.ancestors());
    cy.nodes().forEach(function(n) {
        // Another network's box stays lit around a device that tunnels or
        // links here, but its other contents dim.
        const lit = keep.contains(n) && (n.data('type') !== 'device' || linked.contains(n) || net.descendants().contains(n));
        n.style('opacity', lit ? 1 : 0.15);
    });
    cy.edges().forEach(function(e) {
        e.style('opacity', keep.contains(e.source()) && keep.contains(e.target()) ? 1 : 0.1);
    });
    net.style({ 'border-color': '#e8374a', 'border-width': 3 });

    const section = document.getElementById('detailSection');
    section.style.display = 'block';
    if (section.scrollIntoView) section.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    cy.animate({ fit: { eles: net.union(net.descendants()), padding: 80 }, duration: 500 });
    renderNetworkDetail(net);
}

function table(headers, rows) {
    return '<table><tr>' + headers.map(function(h) { return `<th>${esc(h)}</th>`; }).join('') + '</tr>' +
        rows.map(function(r) { return '<tr>' + r.map(function(c) { return `<td>${esc(c)}</td>`; }).join('') + '</tr>'; }).join('') +
        '</table>';
}

function item(label, value) {
    return `<div class="detail-item"><span class="detail-label">${esc(label)}:</span> ${value}</div>`;
}

function renderNetworkDetail(net) {
    const d = net.data();
    let html = item('Network', esc(d.name));
    if (d.org_name) html += item('Organization', esc(d.org_name));
    if ((d.tags || []).length) html += item('Tags', esc(d.tags.join(', ')));
    (d.problems || []).forEach(function(p) {
        html += `<div class="detail-item detail-problem">⚠ ${esc(p)}</div>`;
    });

    if (d.vpn_mode && d.vpn_mode !== 'none') {
        let vpn = esc(d.vpn_mode);
        if (d.vpn_mode === 'spoke') vpn += (d.hubs || []).length ? ` → ${esc(d.hubs.join(', '))}` : ' with no hubs';
        html += item('AutoVPN', vpn);
        if ((d.vpn_subnets || []).length) html += item('In VPN', esc(d.vpn_subnets.join(', ')));
    } else if ((d.product_types || []).indexOf('appliance') !== -1) {
        html += item('AutoVPN', 'off');
    }

    if (d.vlans) {
        const inVpn = new Set(d.vpn_subnets || []);
        html += `<div class="detail-item"><span class="detail-label">${d.vlans_enabled ? 'VLANs' : 'LAN (VLANs off)'}:</span>` +
            table(['ID', 'Name', 'Subnet', 'MX IP', 'VPN'], d.vlans.map(function(v) {
                return [v.id === null ? '–' : v.id, v.name, v.subnet, v.appliance_ip, inVpn.has(v.subnet) ? 'yes' : ''];
            })) + '</div>';
    }
    if ((d.static_routes || []).length) {
        html += `<div class="detail-item"><span class="detail-label">Static routes:</span>` +
            table(['Name', 'Subnet', 'Next hop', 'On'], d.static_routes.map(function(r) {
                return [r.name, r.subnet, r.gateway_ip, r.enabled ? 'yes' : 'no'];
            })) + '</div>';
    }

    const appliances = net.children('[type="device"][product_type="appliance"]');
    appliances.forEach(function(a) {
        const ups = a.data('uplinks') || [];
        if (!ups.length) return;
        html += `<div class="detail-item"><span class="detail-label">${esc(a.data('name'))} uplinks:</span>` +
            table(['If', 'Status', 'IP', 'Public'], ups.map(function(u) {
                return [u.interface, u.status, u.ip || '', u.public_ip || ''];
            })) + '</div>';
    });

    const counts = Object.keys(d.type_counts || {}).map(function(k) { return plural(d.type_counts[k], k); });
    if (counts.length) html += item('Devices', esc(counts.join(', ')));
    const bad = net.children('[type="device"]').filter(function(n) {
        return n.data('status') === 'offline' || n.data('status') === 'alerting';
    });
    if (bad.length) {
        html += item('Offline / alerting', esc(bad.map(function(n) { return `${n.data('name')} (${n.data('status')})`; }).join(', ')));
    }
    const neighbors = net.children('[type="neighbor"]');
    if (neighbors.length) {
        html += item('Non-Meraki neighbours', esc(neighbors.map(function(n) { return n.data('name'); }).join(', ')));
    }
    html += `<div class="detail-item" style="color:#888">Click a device or tunnel for its details.</div>`;
    document.getElementById('detailPanel').innerHTML = html;
}

function backToOverview() {
    drillDownActive = false;
    expandedNetworks.clear();
    applyVisibility();
    layoutVisible();
    cy.nodes().style('opacity', 1);
    cy.edges().style('opacity', 1);
    cy.nodes('[type="network"]').removeStyle('border-color border-width');
    document.getElementById('detailSection').style.display = 'none';
    cy.animate({ fit: { eles: cy.elements(':visible'), padding: 50 }, duration: 500 });
}

// -------------------------------------------------------------- selection ---

function hideSelection() {
    document.getElementById('selectionSection').style.display = 'none';
}

function showSelection(title, html) {
    document.getElementById('selectionTitle').textContent = title;
    document.getElementById('selectionPanel').innerHTML = html;
    const section = document.getElementById('selectionSection');
    section.style.display = 'block';
    if (section.scrollIntoView) section.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

function linksOf(node) {
    return node.connectedEdges('[type="link"]').map(function(e) {
        const mine = e.source().id() === node.id() ? e.data('source_port') : e.data('target_port');
        const other = e.source().id() === node.id() ? e.target() : e.source();
        const theirs = e.source().id() === node.id() ? e.data('target_port') : e.data('source_port');
        return [mine || '?', other.data('name') || other.id(), theirs || '?', (e.data('protocol') || '').toUpperCase()];
    });
}

function showNodeDetail(node) {
    const d = node.data();
    let html = '';
    if (d.type === 'device') {
        html += item('Name', esc(d.name));
        html += item('Model', esc(d.model));
        html += item('Serial', esc(d.serial));
        html += item('Status', esc(d.status));
        if (d.ha_role) html += item('HA role', esc(d.ha_role));
        if (d.lan_ip) html += item('LAN IP', esc(d.lan_ip));
        if (d.public_ip) html += item('Public IP', esc(d.public_ip));
        if (d.firmware) html += item('Firmware', esc(d.firmware));
        if (d.mac) html += item('MAC', esc(d.mac));
        if ((d.tags || []).length) html += item('Tags', esc(d.tags.join(', ')));
        if (d.address) html += item('Address', esc(d.address));
        if ((d.uplinks || []).length) {
            html += `<div class="detail-item"><span class="detail-label">Uplinks:</span>` +
                table(['If', 'Status', 'IP', 'Gateway', 'Public'], d.uplinks.map(function(u) {
                    return [u.interface, u.status, u.ip || '', u.gateway || '', u.public_ip || ''];
                })) + '</div>';
        }
    } else if (d.type === 'neighbor') {
        html += item('Name', esc(d.name));
        if (d.platform) html += item('Platform', esc(d.platform));
        if (d.version) html += item('Version', esc(d.version));
        if (d.mgmt_ip) html += item('Management IP', esc(d.mgmt_ip));
        if (d.mac) html += item('MAC', esc(d.mac));
        if (d.capabilities) html += item('Capabilities', esc(d.capabilities));
        if (d.description && d.description !== d.platform) html += item('Description', esc(d.description));
        html += '<div class="detail-item" style="color:#888">Not a Meraki device in this scan — seen over LLDP/CDP.</div>';
    } else if (d.type === 'vpn_peer') {
        html += item('Peer', esc(d.name));
        if (d.public_ip) html += item('Public IP', esc(d.public_ip));
        if ((d.private_subnets || []).length) html += item('Private subnets', esc(d.private_subnets.join(', ')));
        if (d.ike_version) html += item('IKE', `v${esc(d.ike_version)}`);
        if (d.ipsec_policies_preset) html += item('IPsec policy', esc(d.ipsec_policies_preset));
        if ((d.network_tags || []).length) html += item('Applies to networks tagged', esc(d.network_tags.join(', ')));
        if (d.unused) html += '<div class="detail-item detail-problem">No appliance reports a tunnel to this peer.</div>';
        else {
            const tunnels = node.connectedEdges('[type="third_party_vpn"]').map(function(e) {
                return [e.source().parent().data('name'), e.data('reachability')];
            });
            html += `<div class="detail-item"><span class="detail-label">Tunnels:</span>${table(['From', 'State'], tunnels)}</div>`;
        }
    } else if (d.type === 'network') {
        html += item('Network', esc(d.name));
        html += '<div class="detail-item" style="color:#888">Not scanned — a VPN peer of a network that was. ' +
            'It may be in a network this API key can\'t read, or filtered out of the scan.</div>';
    }
    // A device's own per-port report says the most, phones included; the
    // drawn links are the fallback when its ports weren't read.
    if (d.type === 'device' && (d.neighbors || []).length) {
        const phones = d.endpoint_count ? `, ${d.endpoint_count} phone/host` : '';
        html += `<div class="detail-item"><span class="detail-label">LLDP/CDP on its ports (${d.neighbors.length}${phones}):</span>` +
            table(['Port', 'Neighbour', 'Their port', 'VLAN'], d.neighbors.map(function(n) {
                return [n.port, n.name + (n.meraki ? '' : ' *'), n.remote_port || '', n.native_vlan == null ? '' : n.native_vlan];
            })) + '<div style="color:#888">* not a Meraki device in this scan. ' +
            'Platform and IP: click the neighbour, or <code>merakimap neighbors</code>.</div></div>';
    }
    const links = d.type === 'neighbor' || (d.type === 'device' && !(d.neighbors || []).length) ? linksOf(node) : [];
    if (links.length) {
        html += `<div class="detail-item"><span class="detail-label">Links (${links.length}):</span>` +
            table(['Port', 'Neighbour', 'Their port', ''], links) + '</div>';
    }
    showSelection(d.type === 'vpn_peer' ? 'VPN Peer' : d.type === 'neighbor' ? 'Neighbour' : 'Device', html);
}

function showEdgeDetail(edge) {
    const d = edge.data();
    let html = '';
    if (d.type === 'autovpn') {
        html += item('Tunnel', esc(d.label));
        html += item('Between', esc(`${edge.source().data('name')} → ${edge.target().data('name')}`));
        html += `<div class="detail-item"><span class="detail-label">As each side reports it:</span>` +
            table(['Network', 'Reachability'], (d.sides || []).map(function(s) { return [s.network, s.reachability]; })) + '</div>';
        if (d.state === 'one_sided') {
            html += '<div class="detail-item detail-problem">Only one side lists the other as a peer. Check the spoke\'s hub list.</div>';
        }
        if (!d.remote_scanned) {
            html += '<div class="detail-item" style="color:#888">The far side wasn\'t scanned, so only this side\'s word is shown.</div>';
        }
    } else if (d.type === 'third_party_vpn') {
        html += item('Tunnel', `IPsec, ${esc(d.reachability)}`);
        html += item('Between', esc(`${edge.source().data('name')} → ${edge.target().data('name')}`));
    } else if (d.type === 'link') {
        html += item('Link', esc((d.protocol || '').toUpperCase()));
        const said = {topology: 'link-layer topology', ports: 'port LLDP/CDP'};
        if ((d.sources || []).length) html += item('Reported by', esc(d.sources.map(function(x) { return said[x] || x; }).join(', ')));
        html += item(edge.source().data('name') || 'A', `port ${esc(d.source_port || '?')}`);
        html += item(edge.target().data('name') || 'B', `port ${esc(d.target_port || '?')}`);
    }
    showSelection(d.type === 'link' ? 'Link' : 'Tunnel', html);
}

// ----------------------------------------------------------------- export ---

function triggerDownload(filename, href) {
    const link = document.createElement('a');
    link.href = href;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
}

function exportBaseName() {
    const chosen = scannedOrgs.length > 1 ? `${scannedOrgs.length}-organizations`
        : (scannedOrgs.length === 1 ? orgName(scannedOrgs[0]) : 'meraki');
    const slug = chosen.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
    return `meraki-mapper-${slug || 'scan'}-${new Date().toISOString().slice(0, 10)}`;
}

function exportGraphImage() {
    if (!cy || cy.elements(':visible').length === 0) {
        showStatus('exportStatus', 'Nothing to export — run a scan first', 'error');
        return;
    }
    try {
        triggerDownload(`${exportBaseName()}.png`, cy.png({ full: true, scale: 2, bg: '#ffffff' }));
        showStatus('exportStatus', 'Diagram saved as PNG', 'success');
    } catch (e) {
        showStatus('exportStatus', `PNG export failed: ${e.message}`, 'error');
    }
}

async function exportGraphJson() {
    try {
        const res = await fetch('/api/graph/json');
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'No scan data available');
        const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }));
        triggerDownload(`${exportBaseName()}.json`, url);
        URL.revokeObjectURL(url);
        showStatus('exportStatus', `Graph saved as JSON (${Object.keys(data.graph.nodes).length} nodes)`, 'success');
    } catch (e) {
        showStatus('exportStatus', `JSON export failed: ${e.message}`, 'error');
    }
}

function resetGraphView() {
    if (cy) cy.elements().remove();
    drillDownActive = false;
    allNetworks = [];
    selectedNetworks = new Set();
    expandedNetworks = new Set();
    ['netFilterSection', 'netStatus', 'exportSection', 'graphInfo', 'problemSection',
     'detailSection', 'selectionSection', 'limitSection'].forEach(function(id) {
        document.getElementById(id).style.display = 'none';
    });
    document.getElementById('diagramTitle').textContent = 'Meraki Topology';
}

async function clearGraph() {
    try {
        await fetch('/api/graph/clear', { method: 'POST' });
        resetGraphView();
        showStatus('scanStatus', 'Graph cleared', 'success');
    } catch (e) {
        showStatus('scanStatus', `Error: ${e.message}`, 'error');
    }
}

document.addEventListener('DOMContentLoaded', async function() {
    document.addEventListener('keydown', function(evt) {
        if (evt.key === 'Escape' && drillDownActive) backToOverview();
    });
    if (await checkIdentity()) loadOrganizations();
});
