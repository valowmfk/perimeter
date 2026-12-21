"""Checks page API (OBS-16): ping hosts and http(s) URLs for /api/sd/probes, stored in coverage.yml.

GET    /api/checks          -> {"ping": [...], "http": [...]}
POST   /api/checks          {"type": "ping"|"http", "name", "address"|"url", "severity"}
DELETE /api/checks/<name>   only entries the page added
"""

from flask import Blueprint, jsonify, request

from helpers import checks
from .audit import audit_log
from .shared import api_error

checks_bp = Blueprint("checks", __name__)


@checks_bp.route("/api/checks")
def api_checks_list():
    try:
        return jsonify(checks.list_checks())
    except (ValueError, OSError) as e:
        return api_error(f"coverage.yml unreadable: {e}", 500)


@checks_bp.route("/api/checks", methods=["POST"])
def api_checks_add():
    data = request.get_json(silent=True) or {}
    kind, name, severity = data.get("type"), str(data.get("name", "")), str(data.get("severity", ""))
    try:
        if kind == "ping":
            entry = checks.add_ping(name, str(data.get("address", "")), severity)
            target = entry["address"]
        elif kind == "http":
            entry = checks.add_http(name, str(data.get("url", "")), severity)
            target = entry["url"]
        else:
            return api_error("type must be ping or http")
    except checks.Refused as e:
        return api_error(str(e))
    except (ValueError, OSError) as e:  # existing file broken or unwritable: nothing saved
        return api_error(f"coverage.yml: {e}", 409)
    audit_log("probe_added", entry["name"], f"type={kind} target={target} severity={entry['severity']}")
    return jsonify({"status": "ok", "type": kind, **entry})


@checks_bp.route("/api/checks/<name>", methods=["DELETE"])
def api_checks_remove(name):
    try:
        entry = checks.remove(name)
    except checks.Refused as e:
        return api_error(str(e))
    except (ValueError, OSError) as e:
        return api_error(f"coverage.yml: {e}", 409)
    target = entry.get("url") or entry.get("address", "")
    audit_log("probe_removed", name, f"type={entry['type']} target={target} severity={entry.get('severity', '')}")
    return jsonify({"status": "ok", "name": name})
