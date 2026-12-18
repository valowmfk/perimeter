"""
Alerting dead-man's switch — durable heartbeat state + stale-check state machine.

Perimeter (on its own VM, outside k3s) is the outside observer for the in-cluster
Prometheus/Alertmanager pipeline. Alertmanager's always-firing "Watchdog" alert
is routed to POST /api/alerts/heartbeat ~1x/min. If those heartbeats stop, the
pipeline is down — and Perimeter pages via its OWN Discord webhook (NOT through
Alertmanager, which is the thing that's down).

Purely observational: this path touches only its own state row + Discord. No
Proxmox/SSH/Pi-hole creds, no LLM. Dormant until both SOPS secrets are set.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import requests

from axapi.utils import qlog, qlog_error
from config import cfg

COMPONENT = "ALERTS"
DB_PATH = cfg.ROOT_DIR / "state" / "updates.db"

STALE_SECONDS = 600       # no heartbeat for >10 min ⇒ pipeline DOWN
RENOTIFY_SECONDS = 14400  # re-page at most every 4h while still down
GRACE_SECONDS = 600       # after worker start, stay quiet 10 min (a restart never pages)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_heartbeat (
    id                INTEGER PRIMARY KEY CHECK (id = 1),  -- singleton row
    last_heartbeat_at TEXT,
    state             TEXT,     -- ok | down | unknown
    down_since        TEXT,
    last_notify_at    TEXT
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO alert_heartbeat (id, state) VALUES (1, 'unknown')")
        yield conn
        conn.commit()
    finally:
        conn.close()


def configured() -> bool:
    """Feature is live only with both the inbound token and the outbound webhook."""
    return bool(cfg.AM_HEARTBEAT_TOKEN and cfg.DISCORD_WEBHOOK_URL)


def record_heartbeat() -> None:
    """Called by the webhook on an accepted Watchdog heartbeat."""
    with _db() as conn:
        conn.execute("UPDATE alert_heartbeat SET last_heartbeat_at = ? WHERE id = 1", (_iso(_now()),))


def get_status() -> dict:
    with _db() as conn:
        r = conn.execute("SELECT * FROM alert_heartbeat WHERE id = 1").fetchone()
    last = _parse(r["last_heartbeat_at"])
    age = None if last is None else max(0, int((_now() - last).total_seconds()))
    return {
        "configured": configured(),
        "state": r["state"] or "unknown",
        "last_heartbeat_at": r["last_heartbeat_at"],
        "age_seconds": age,
        "down_since": r["down_since"],
    }


def _discord(content: str) -> None:
    """Best-effort Discord webhook post. Never raises; never logs the URL."""
    if not cfg.DISCORD_WEBHOOK_URL:
        return
    try:
        requests.post(cfg.DISCORD_WEBHOOK_URL, json={"content": content}, timeout=10)
    except requests.RequestException as e:
        # Only the exception type: requests puts the webhook URL (its secret token) in str(e).
        qlog_error(COMPONENT, f"Discord notify failed: {type(e).__name__}")


def _fmt(seconds) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def evaluate_and_notify(now: datetime | None = None, process_start: datetime | None = None,
                        stale: int = STALE_SECONDS, renotify: int = RENOTIFY_SECONDS,
                        grace: int = GRACE_SECONDS) -> dict:
    """Run every 60s by the Celery beat task. Returns the action taken (for tests/logs).

    fresh → ok (and RECOVERED message on the down→ok edge); stale → DOWN (one page,
    re-paged every `renotify` while still down); startup grace suppresses paging for
    `grace` seconds after the worker started so a Perimeter restart never pages.
    """
    now = now or _now()
    with _db() as conn:
        r = conn.execute("SELECT * FROM alert_heartbeat WHERE id = 1").fetchone()
        last = _parse(r["last_heartbeat_at"])
        state = r["state"] or "unknown"
        age = None if last is None else (now - last).total_seconds()

        if age is not None and age <= stale:          # fresh
            if state == "down":
                down_since = _parse(r["down_since"])
                dur = _fmt((now - down_since).total_seconds()) if down_since else "an unknown time"
                _discord(f"✅ Alerting pipeline RECOVERED — Watchdog heartbeats resumed (was down {dur}).")
                qlog(COMPONENT, f"heartbeat recovered after {dur}")
                conn.execute("UPDATE alert_heartbeat SET state='ok', down_since=NULL, last_notify_at=NULL WHERE id=1")
                return {"action": "recovered", "state": "ok"}
            conn.execute("UPDATE alert_heartbeat SET state='ok' WHERE id=1")
            return {"action": "ok", "state": "ok"}

        # stale, or never seen a heartbeat
        if process_start is not None and (now - process_start).total_seconds() < grace:
            return {"action": "grace", "state": state}

        age_txt = _fmt(age) if age is not None else f">{_fmt(stale)}"
        if state != "down":
            _discord(f"🚨 Alerting pipeline DOWN — no Alertmanager Watchdog heartbeat for {age_txt}. "
                     "Prometheus/Alertmanager or the k3s cluster may be down.")
            qlog_error(COMPONENT, f"heartbeat DOWN (age {age_txt})")
            conn.execute("UPDATE alert_heartbeat SET state='down', down_since=?, last_notify_at=? WHERE id=1",
                         (_iso(now), _iso(now)))
            return {"action": "down", "state": "down"}

        last_notify = _parse(r["last_notify_at"])
        if last_notify is None or (now - last_notify).total_seconds() >= renotify:
            _discord(f"🚨 Alerting pipeline STILL DOWN — no heartbeat for {age_txt}.")
            conn.execute("UPDATE alert_heartbeat SET last_notify_at=? WHERE id=1", (_iso(now),))
            return {"action": "renotify", "state": "down"}
        return {"action": "down-quiet", "state": "down"}
