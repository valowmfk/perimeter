"""
Alerting dead-man's switch webhook.

POST /api/alerts/heartbeat — Alertmanager routes its always-firing "Watchdog"
alert here ~1x/min. Bearer-auth, records the heartbeat timestamp. The staleness
check + Discord paging live in the Celery beat task (perimeter.alertmanager_
heartbeat_check); this endpoint only ingests.

GET /api/alerts/heartbeat/status — read-only status for the dashboard chip.

POST /api/alerts/intake — Alertmanager's second receiver (OBS-12): warning and
critical groups, resolves included. Queued in Redis for the Discord bot
(bot/, its own service), which folds and triages them; this endpoint only ingests.

Observational only: no cluster/Proxmox/SSH/Pi-hole access on this path.
"""

import hmac

from flask import Blueprint, jsonify, request

from config import cfg
from helpers import heartbeat
from .shared import api_error

alerts_bp = Blueprint("alerts", __name__)

_BEARER = "Bearer "


def _authorized(req, token: str) -> bool:
    """Constant-time Bearer-token check (bytes, so a non-ASCII header can't raise). Caller guarantees token is set."""
    header = req.headers.get("Authorization", "")
    if not header.startswith(_BEARER):
        return False
    return hmac.compare_digest(header[len(_BEARER):].encode(), token.encode())


@alerts_bp.route("/api/alerts/heartbeat", methods=["POST"])
def api_alerts_heartbeat():
    if not cfg.AM_HEARTBEAT_TOKEN:
        return api_error("heartbeat token not configured", 503)
    if not _authorized(request, cfg.AM_HEARTBEAT_TOKEN):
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


INTAKE_KEY = "perimeter:alerts:intake"   # Redis list the bot BRPOPs; newest at the head
INTAKE_MAX = 1000                        # bot down for long: keep the newest, drop the oldest
INTAKE_SEVERITIES = {"warning", "critical"}


@alerts_bp.route("/api/alerts/intake", methods=["POST"])
def api_alerts_intake():
    import json

    import redis

    if not cfg.AM_INTAKE_TOKEN:
        return api_error("intake token not configured", 503)
    if not _authorized(request, cfg.AM_INTAKE_TOKEN):
        return api_error("unauthorized", 401)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("alerts"), list) or not data.get("groupKey"):
        return api_error("not an Alertmanager webhook payload", 400)
    alerts = [a for a in data["alerts"] if isinstance(a, dict)
              and (a.get("labels") or {}).get("severity") in INTAKE_SEVERITIES and a.get("fingerprint")]
    if not alerts:
        return jsonify({"ok": True, "queued": 0})  # info-only or malformed alerts: nothing for the bot
    group = {k: data.get(k) for k in ("status", "groupKey", "groupLabels", "commonLabels", "commonAnnotations",
                                       "externalURL")}
    group["alerts"] = alerts
    r = redis.Redis.from_url(cfg.REDIS_URL)
    r.lpush(INTAKE_KEY, json.dumps(group))
    r.ltrim(INTAKE_KEY, 0, INTAKE_MAX - 1)
    return jsonify({"ok": True, "queued": len(alerts)})
