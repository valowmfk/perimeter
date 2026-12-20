"""
perimeter-discord service loop: take Alertmanager groups from the Redis queue Perimeter's
/api/alerts/intake fills, fold them into incidents, and post triage under the alert in Discord.

Run: <venv>/bin/python -m perimeter_bot.main   (cwd = bot/). Secrets come from Perimeter's SOPS file.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
from dataclasses import asdict
from pathlib import Path

import httpx2
import redis

from . import gateway, triage
from .runbooks import Runbooks
from .discord_rest import Discord
from .incidents import Incident, fold

INTAKE_KEY = "perimeter:alerts:intake"  # same as routes/alerts_bp.py
FIND_RETRIES = 3                        # Alertmanager's Discord post can land a few seconds after ours
log = logging.getLogger("perimeter-discord")


class Store:
    """Open incidents by groupKey (closed ones are kept for history)."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("CREATE TABLE IF NOT EXISTS incidents (id INTEGER PRIMARY KEY, group_key TEXT NOT NULL, "
                        "closed INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL)")

    def open_incident(self, group_key: str) -> tuple[int | None, Incident | None]:
        row = self.db.execute("SELECT id, data FROM incidents WHERE group_key=? AND closed=0 ORDER BY id DESC LIMIT 1",
                              (group_key,)).fetchone()
        if not row:
            return None, None
        d = json.loads(row[1])
        d["seen"], d["resolved"] = set(d["seen"]), set(d["resolved"])
        return row[0], Incident(**d)

    def save(self, row_id: int | None, inc: Incident) -> int:
        d = asdict(inc)
        d["seen"], d["resolved"] = sorted(inc.seen), sorted(inc.resolved)
        if row_id is None:
            cur = self.db.execute("INSERT INTO incidents (group_key, closed, data) VALUES (?,?,?)",
                                  (inc.group_key, int(inc.closed), json.dumps(d)))
            row_id = cur.lastrowid
        else:
            self.db.execute("UPDATE incidents SET closed=?, data=? WHERE id=?", (int(inc.closed), json.dumps(d), row_id))
        self.db.commit()
        return row_id


def _title(alerts: list[dict]) -> str:
    l = alerts[0].get("labels", {})
    return " ".join(x for x in (l.get("alertname", "alert"), l.get("vm") or l.get("namespace") or "") if x)


def _names(alerts: list[dict]) -> str:
    return ", ".join(sorted({_title([a]) for a in alerts}))


class Bot:
    def __init__(self, discord: Discord, store: Store, channels: dict[str, str], triage_fn, runbooks=None):
        self.discord, self.store, self.channels, self.triage_fn = discord, store, channels, triage_fn
        self.runbooks = runbooks  # OBS-13 buttons; None = off

    def _thread_for(self, inc: Incident, alerts: list[dict]) -> None:
        """Thread under Alertmanager's own message (found by its fp: tags), else under ours."""
        inc.channel_id = self.channels[inc.severity]
        fps = {a["fingerprint"] for a in alerts}
        msg = None
        for attempt in range(FIND_RETRIES):
            msg = self.discord.find_alert_message(inc.channel_id, fps)
            if msg:
                break
            time.sleep(5 * (attempt + 1))
        if not msg:
            tags = " ".join(f"fp:{fp}" for fp in sorted(fps))
            msg = self.discord.post(inc.channel_id, f"**{_names(alerts)}** (alert message not found)\n-# {tags}")
        inc.thread_id = self.discord.start_thread(inc.channel_id, msg, f"triage: {_title(alerts)}")

    def _triage(self, inc: Incident, alerts: list[dict], group: dict, followup: bool) -> None:
        try:
            result = self.triage_fn(alerts, group, followup)
            log.info("triage %s: %d tool calls: %s", inc.group_key, len(result.calls), "; ".join(result.calls))
            self.discord.post(inc.thread_id, f"{result.text}\n-# {len(result.calls)} read-only tool calls")
        except Exception as exc:  # never lose the incident over a failed triage
            log.exception("triage failed for %s", inc.group_key)
            self.discord.post(inc.thread_id, f"Triage failed ({type(exc).__name__}); look at this one directly.")

    def handle(self, group: dict) -> None:
        row_id, inc = self.store.open_incident(group["groupKey"])
        inc, actions = fold(inc, group, time.time())
        if inc is None:
            return
        for kind, alerts in actions:
            if kind == "triage":
                self._thread_for(inc, alerts)
                row_id = self.store.save(row_id, inc)  # keep the thread even if triage then fails
                self._triage(inc, alerts, group, followup=False)
            elif kind == "followup":
                self._triage(inc, alerts, group, followup=True)
            elif kind == "resolved":
                self.discord.post(inc.thread_id, f"✅ resolved: {_names(alerts)}")
            elif kind == "closed":
                mins = int((time.time() - inc.opened) / 60)
                self.discord.post(inc.thread_id, f"All clear: resolved after {mins // 60}h {mins % 60}m.")
                self.discord.archive(inc.thread_id)
        if actions:
            row_id = self.store.save(row_id, inc)
        if self.runbooks and row_id is not None and inc.thread_id and not inc.closed:
            # Every delivery, repeats included: an expired or failed proposal is offered again on the next repeat
            open_fps = inc.seen - inc.resolved
            try:
                self.runbooks.offer(row_id, inc.thread_id, [a for a in group.get("alerts", [])
                                                            if a.get("fingerprint") in open_fps])
            except Exception:
                log.exception("runbook offer failed for %s", inc.group_key)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))
    from utils.sops_env import load_env
    env = {**load_env(required=True), **os.environ}
    state = Path(env.get("PERIMETER_STATE_DIR", "/var/lib/perimeter"))
    servers = {"perimeter": ("http://127.0.0.1:8080/mcp", env["PERIMETER_BOT_MCP_TOKEN"]),
               "grafana": (env["PERIMETER_BOT_GRAFANA_MCP_URL"], env["PERIMETER_BOT_GRAFANA_TOKEN"])}
    db = state / "state" / "discord_bot.db"
    store = Store(db)
    runbooks = None
    if env.get("PERIMETER_RUNBOOK_TOKEN") and env.get("PERIMETER_DISCORD_APPROVER_ID"):
        perimeter = httpx2.Client(base_url="http://127.0.0.1:8080", timeout=30,
                                  headers={"Authorization": f"Bearer {env['PERIMETER_RUNBOOK_TOKEN']}"})
        runbooks = Runbooks(db, Discord(env["PERIMETER_DISCORD_BOT_TOKEN"]), env["PERIMETER_DISCORD_APPROVER_ID"],
                            perimeter, enabled=env.get("PERIMETER_RUNBOOKS_ENABLED", "1") == "1")
        gateway.start(env["PERIMETER_DISCORD_BOT_TOKEN"], runbooks.on_click)
    else:
        log.info("runbook buttons off (PERIMETER_RUNBOOK_TOKEN / PERIMETER_DISCORD_APPROVER_ID not set)")
    bot = Bot(Discord(env["PERIMETER_DISCORD_BOT_TOKEN"]), store,
              {"critical": env["PERIMETER_DISCORD_CHANNEL_CRITICAL"], "warning": env["PERIMETER_DISCORD_CHANNEL_WARNING"]},
              lambda alerts, group, followup: asyncio.run(
                  triage.run(alerts, group, servers, env["PERIMETER_BOT_ANTHROPIC_API_KEY"], followup)),
              runbooks)
    r = redis.Redis.from_url(env.get("REDIS_URL", "redis://localhost:6379/0"))
    log.info("perimeter-discord up; waiting on %s", INTAKE_KEY)
    while True:
        item = r.brpop(INTAKE_KEY, timeout=60)  # oldest first (intake LPUSHes)
        if item:
            try:
                bot.handle(json.loads(item[1]))
            except Exception:
                log.exception("could not handle a group; dropped")


if __name__ == "__main__":
    main()
