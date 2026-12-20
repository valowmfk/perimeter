"""
Brief page API (feature flag "brief"): qbrain's daily brief, read-only, plus "Run now".

GET  /api/brief/latest          newest record (+ age_hours); 404 until qbrain has run
GET  /api/brief/history         past runs, newest first (summary fields)
GET  /api/brief/<ts>            one past run
POST /api/brief/run             start qbrain.service (oneshot; a double click is a no-op)
GET  /api/handoffs              OBS-14 agent handoffs: all open, then the newest acked (read-only)
"""

from flask import Blueprint, jsonify

from helpers import brief
from .audit import audit_log
from .shared import api_error

brief_bp = Blueprint("brief", __name__)


@brief_bp.route("/api/brief/latest")
def api_brief_latest():
    d = brief.latest()
    return jsonify(d) if d is not None else api_error("no brief yet (or qbrain's state dir is not readable)", 404)


@brief_bp.route("/api/brief/history")
def api_brief_history():
    return jsonify(brief.history())


@brief_bp.route("/api/brief/<ts>")
def api_brief_get(ts):
    d = brief.get(ts)
    return jsonify(d) if d is not None else api_error("no such brief", 404)


@brief_bp.route("/api/brief/run", methods=["POST"])
def api_brief_run():
    ok, msg = brief.start_run()
    audit_log("brief_run", "qbrain.service", msg)
    return jsonify({"ok": True}) if ok else api_error(f"could not start qbrain: {msg}", 500)


@brief_bp.route("/api/handoffs")
def api_handoffs():
    from helpers import handoffs
    return jsonify(handoffs.for_brief())
