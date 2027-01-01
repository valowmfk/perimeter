"""
Brief page API (feature flag "brief"): qbrain's daily brief from the cluster's qbrain API,
read-only, plus "Run now". Any API failure is a 502 whose message the page shows.

GET  /api/brief/latest          newest record (+ age_hours)
GET  /api/brief/history         the last 14 runs, newest first (summary fields)
GET  /api/brief/<ts>            one of those runs
POST /api/brief/run             ask qbrain to run: 202 started, 409 already running, 429 too soon
GET  /api/handoffs              OBS-14 agent handoffs: all open, then the newest acked (read-only)
"""

from flask import Blueprint, jsonify

from helpers import brief
from .audit import audit_log
from .shared import api_error

brief_bp = Blueprint("brief", __name__)


@brief_bp.errorhandler(brief.BriefApiError)
def _api_down(e):
    return api_error(str(e), 502)


@brief_bp.route("/api/brief/latest")
def api_brief_latest():
    return jsonify(brief.latest())


@brief_bp.route("/api/brief/history")
def api_brief_history():
    return jsonify(brief.history())


@brief_bp.route("/api/brief/<ts>")
def api_brief_get(ts):
    d = brief.get(ts)
    return jsonify(d) if d is not None else api_error("no such brief (only the last 14 are kept)", 404)


@brief_bp.route("/api/brief/run", methods=["POST"])
def api_brief_run():
    code, msg = brief.start_run()
    audit_log("brief_run", "qbrain API", f"HTTP {code}: {msg}")
    if code == 202:
        return jsonify({"ok": True, "message": msg}), 202
    return api_error(msg, code if code in (409, 429) else 502)


@brief_bp.route("/api/handoffs")
def api_handoffs():
    from helpers import handoffs
    return jsonify(handoffs.for_brief())
