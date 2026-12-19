"""
Brief page backend: reads qbrain's output (read-only) and pages Discord about it.

qbrain (installed by playbooks/deploy-qbrain.yml) writes QBRAIN_DIR/latest.json and
briefs/<ts>.json. Perimeter never writes there; its only action is starting the
qbrain.service oneshot (allowed for its user by a polkit rule for exactly that unit).

Discord gets a post only when there is something to read: a new brief whose status
isn't all_clear, a failed run, or no new brief for MISSING_HOURS. Quiet days stay quiet.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone

from axapi.utils import qlog
from config import cfg
from helpers import heartbeat

COMPONENT = "BRIEF"
DB_PATH = cfg.DB_PATH
MISSING_HOURS = 26
HISTORY_LIMIT = 60
DISCORD_MAX = 1900  # Discord rejects content over 2000 chars
TS_RE = re.compile(r"^\d{8}T\d{6}Z$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS brief_notify (
    id                INTEGER PRIMARY KEY CHECK (id = 1),  -- singleton row
    last_seen         TEXT,   -- generated_at of the newest brief already handled
    missing_notified  TEXT    -- set while a "Brief missing" page is outstanding
);
"""


@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO brief_notify (id) VALUES (1)")
        yield conn
        conn.commit()
    finally:
        conn.close()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(s: str | None) -> datetime | None:
    try:
        return datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _read(path) -> dict | None:
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def latest(now: datetime | None = None) -> dict | None:
    """The newest record, plus age_hours (None if qbrain hasn't run or isn't readable)."""
    d = _read(cfg.QBRAIN_DIR / "latest.json")
    if d is not None:
        gen = _ts(d.get("generated_at"))
        d["age_hours"] = None if gen is None else round(((now or _now()) - gen).total_seconds() / 3600, 1)
    return d


def get(ts: str) -> dict | None:
    if not TS_RE.match(ts or ""):
        return None
    return _read(cfg.QBRAIN_DIR / "briefs" / f"{ts}.json")


def history(limit: int = HISTORY_LIMIT) -> list[dict]:
    """Newest first, summary fields only."""
    out = []
    for p in sorted((cfg.QBRAIN_DIR / "briefs").glob("*.json"), reverse=True)[:limit]:
        d = _read(p) or {"ok": False, "error": "unreadable record"}
        b = d.get("brief") or {}
        out.append({
            "generated_at": p.stem, "ok": bool(d.get("ok")), "error": d.get("error"),
            "status": b.get("status"), "headline": b.get("headline"),
            "attention": len(b.get("attention") or []),
        })
    return out


def start_run() -> tuple[bool, str]:
    """Start the oneshot without waiting (~40s). Starting a running oneshot is a no-op."""
    try:
        r = subprocess.run(["systemctl", "--no-ask-password", "start", "--no-block", "qbrain.service"],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, type(e).__name__
    return r.returncode == 0, (r.stderr.strip()[:300] or "started")


def _link() -> str:
    return f"\n{cfg.BASE_URL}/" if cfg.BASE_URL else ""


def evaluate_and_notify(now: datetime | None = None) -> dict:
    """Run every few minutes by the Celery beat task. Returns the action taken."""
    now = now or _now()
    d = latest(now)
    with _db() as conn:
        r = conn.execute("SELECT * FROM brief_notify WHERE id = 1").fetchone()
        age = None if d is None else d.get("age_hours")

        if age is None or age > MISSING_HOURS:
            if r["missing_notified"]:
                return {"action": "missing-quiet"}
            since = "never ran" if d is None else f"last one {age:.0f}h ago"
            heartbeat._discord(f"⚠️ Brief missing: no new brief for {MISSING_HOURS}h ({since}).{_link()}")
            conn.execute("UPDATE brief_notify SET missing_notified=? WHERE id=1",
                         (now.strftime("%Y-%m-%dT%H:%M:%SZ"),))
            return {"action": "missing"}

        conn.execute("UPDATE brief_notify SET missing_notified=NULL WHERE id=1")
        gen = d.get("generated_at")
        if gen == r["last_seen"]:
            return {"action": "seen"}
        conn.execute("UPDATE brief_notify SET last_seen=? WHERE id=1", (gen,))

        if not d.get("ok"):
            msg = f"⚠️ Brief failed: {d.get('error') or 'unknown error'}"
        elif (d.get("brief") or {}).get("status") != "all_clear":
            msg = d.get("digest") or (d.get("brief") or {}).get("headline") or "Brief needs attention"
        else:
            return {"action": "quiet"}
        heartbeat._discord(msg[:DISCORD_MAX] + _link())
        qlog(COMPONENT, f"posted brief {gen} to Discord")
        return {"action": "posted"}
