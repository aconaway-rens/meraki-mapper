"""Flask app for Meraki topology visualization.

The app reads the Dashboard API with the API key in its environment
(MERAKI_DASHBOARD_API_KEY, or app/.env). There is no per-user sign-in: anyone
who can reach this app's port reads Meraki as that key, so bind it to
localhost or a trusted network.

Set MERAKI_SNAPSHOT to a ``merakimap export`` file to draw that instead —
no key, no network access, the same diagram. Without either, the sidebar
offers the bundled demo snapshot (POST /api/source).
"""

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

# Load app/.env for local runs (Docker injects these via env_file). Loaded
# before the ingest imports, which read MERAKI_* settings.
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from graph_builder import TopologyGraph  # noqa: E402
from meraki_client import MerakiError  # noqa: E402
from meraki_ingest import WEB_PARTS, MerakiIngestor, scan_organization  # noqa: E402
from snapshot import SnapshotError, SnapshotIngestor  # noqa: E402
from version import __version__  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Global state (in-memory). Gunicorn runs one worker (see Dockerfile) so a
# scan and the graph request that follows it land in the same process.
current_graph = None
current_org_ids = []
_ingestor = None
_ingestor_lock = threading.Lock()

# The bundled demo: samples/ beside app/ (in Docker, /samples beside /app).
DEMO_SNAPSHOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "samples", "demo-snapshot.yaml")


def get_ingestor():
    """The process-wide ingestor: a snapshot file if one is named, else the API."""
    global _ingestor
    with _ingestor_lock:
        if _ingestor is None:
            path = os.getenv("MERAKI_SNAPSHOT")
            if path:
                _ingestor = SnapshotIngestor(resolve_snapshot(path), warn=logger.warning)
            else:
                _ingestor = MerakiIngestor()
        return _ingestor


def resolve_snapshot(path: str) -> str:
    """A relative snapshot path: from where the app was started, else the repo root.

    The same setting then works in app/.env whether the app is started from
    the repo root, from app/, or under Docker.
    """
    if os.path.isabs(path) or os.path.exists(path):
        return path
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.join(root, path)
    return candidate if os.path.exists(candidate) else path


def error_text(e: Exception) -> str:
    return e.short if isinstance(e, MerakiError) else (str(e).splitlines()[0] if str(e) else type(e).__name__)


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html", version=__version__)


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "healthy", "version": __version__,
                    "graph_available": current_graph is not None})


@app.route("/api/identity", methods=["GET"])
def identity():
    """Whose key the app is reading with, or which snapshot it's reading."""
    demo = os.path.exists(DEMO_SNAPSHOT)
    try:
        return jsonify({**get_ingestor().describe(), "demo_available": demo})
    except (MerakiError, SnapshotError) as e:
        logger.error(f"No usable Meraki source: {e}")
        return jsonify({"authenticated": False, "error": str(e), "demo_available": demo}), 503


@app.route("/api/source", methods=["POST"])
def set_source():
    """Switch what the app reads: ``demo`` (the bundled snapshot) or ``api``.

    Only the bundled file can be chosen here, never a path from the request.
    Switching drops the current graph, which came from the other source.
    """
    global _ingestor, current_graph, current_org_ids
    source = (request.get_json(silent=True) or {}).get("source")
    if source not in ("demo", "api"):
        return jsonify({"error": "source must be 'demo' or 'api'"}), 400
    with _ingestor_lock:
        try:
            if source == "demo":
                _ingestor = SnapshotIngestor(DEMO_SNAPSHOT, warn=logger.warning)
            else:
                path = os.getenv("MERAKI_SNAPSHOT")
                _ingestor = SnapshotIngestor(resolve_snapshot(path), warn=logger.warning) if path else MerakiIngestor()
        except (MerakiError, SnapshotError) as e:
            return jsonify({"error": str(e)}), 503
        current_graph, current_org_ids = None, []
    logger.info(f"Source switched to {source}")
    return jsonify({"status": "ok", "source": source})


@app.route("/api/organizations", methods=["GET"])
def get_organizations():
    try:
        return jsonify({"organizations": get_ingestor().get_organizations()})
    except (MerakiError, SnapshotError) as e:
        logger.error(f"Error listing organizations: {e}")
        return jsonify({"error": error_text(e)}), 502


@app.route("/api/scan", methods=["POST"])
def scan():
    """Scan one or more organizations into a single graph.

    Takes ``org_ids``. Organizations are scanned two at a time — Meraki's
    rate limit is per organization, but the client's throttle is shared, so
    more in parallel only queues. One that fails is reported in ``skipped``
    and left out; the rest still draw.
    """
    global current_graph, current_org_ids

    data = request.get_json(silent=True) or {}
    ids = list(dict.fromkeys(str(i) for i in (data.get("org_ids") or []) if i))
    if not ids:
        return jsonify({"error": "org_ids required"}), 400

    ingestor = get_ingestor()
    try:
        orgs = {o["id"]: o for o in ingestor.get_organizations()}
    except (MerakiError, SnapshotError) as e:
        return jsonify({"error": error_text(e)}), 502

    def one(org_id):
        org = orgs.get(org_id) or {"id": org_id, "name": org_id}
        try:
            return org, scan_organization(ingestor, org, WEB_PARTS, progress=logger.info), None
        except MerakiError as e:
            logger.error(f"Error scanning organization {org['name']}: {e}")
            return org, None, error_text(e)

    logger.info(f"Starting scan of {len(ids)} organization(s)")
    with ThreadPoolExecutor(max_workers=min(len(ids), 2)) as pool:
        results = list(pool.map(one, ids))

    scans = [s for _, s, _ in results if s]
    skipped = [{"org_id": o["id"], "name": o["name"], "error": err} for o, s, err in results if not s]
    if not scans:
        return jsonify({"error": "; ".join(f"{s['name']}: {s['error']}" for s in skipped)}), 502

    try:
        graph = TopologyGraph()
        graph.build_from_scans(scans)
    except Exception as e:
        logger.exception("Error building graph")
        return jsonify({"error": str(e)}), 500
    current_graph = graph
    current_org_ids = [s["organization_id"] for s in scans]

    logger.info(f"Scan complete: {len(graph.nodes)} nodes, {len(graph.edges)} edges")
    return jsonify({
        "status": "success",
        "org_ids": current_org_ids,
        "skipped": skipped,
        "warnings": graph.warnings,
        "nodes_count": len(graph.nodes),
        "edges_count": len(graph.edges),
    })


@app.route("/api/graph", methods=["GET"])
def get_graph():
    if current_graph is None:
        return jsonify({"error": "No scan data available. Run /api/scan first."}), 400
    return jsonify({"org_ids": current_org_ids, "warnings": current_graph.warnings,
                    "graph": current_graph.to_cytoscape_format()})


@app.route("/api/graph/json", methods=["GET"])
def get_graph_json():
    if current_graph is None:
        return jsonify({"error": "No scan data available. Run /api/scan first."}), 400
    return jsonify({"org_ids": current_org_ids, "version": __version__,
                    "graph": current_graph.to_dict()})


@app.route("/api/graph/clear", methods=["POST"])
def clear_graph():
    global current_graph, current_org_ids
    current_graph = None
    current_org_ids = []
    return jsonify({"status": "graph cleared"})


@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(500)
def server_error(e):
    logger.error(f"Server error: {e}")
    return jsonify({"error": "Internal server error"}), 500


if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8080")),
        debug=os.getenv("FLASK_ENV") == "development",
    )
