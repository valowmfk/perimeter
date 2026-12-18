"""
Alerting dead-man's switch webhook.

POST /api/alerts/heartbeat — Alertmanager routes its always-firing "Watchdog"
alert here ~1x/min. Bearer-auth, records the heartbeat timestamp. The staleness
check + Discord paging live in the Celery beat task (perimeter.alertmanager_
heartbeat_check); this endpoint only ingests.

GET /api/alerts/heartbeat/status — read-only status for the dashboard chip.

Observational only: no cluster/Proxmox/SSH/Pi-hole access on this path.
"""

import hmac

from flask import Blueprint, jsonify, request

from config import cfg
from helpers import heartbeat
from .shared import api_error

alerts_bp = Blueprint("alerts", __name__)

_BEARER = "Bearer "


def _authorized(req) -> bool:
    """Constant-time Bearer-token check. Caller guarantees the token is set."""
    header = req.headers.get("Authorization", "")
    if not header.startswith(_BEARER):
        return False
    return hmac.compare_digest(header[len(_BEARER):], cfg.AM_HEARTBEAT_TOKEN)


@alerts_bp.route("/api/alerts/heartbeat", methods=["POST"])
def api_alerts_heartbeat():
    if not cfg.AM_HEARTBEAT_TOKEN:
        return api_error("heartbeat token not configured", 503)
    if not _authorized(request):
        return api_error("unauthorized", 401)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return api_error("malformed JSON body", 400)
    alerts = data.get("alerts")
    firing_watchdog = isinstance(alerts, list) and any(
        isinstance(a, dict)
        and (a.get("labels") or {}).get("alertname") == "Watchdog"
        and a.get("status") == "firing"
        for a in alerts
    )
    if not firing_watchdog:
        return api_error("no firing Watchdog alert in payload", 422)
    heartbeat.record_heartbeat()
    return jsonify({"ok": True})


@alerts_bp.route("/api/alerts/heartbeat/status")
def api_alerts_heartbeat_status():
    return jsonify(heartbeat.get_status())
