"""
OBS-13: runbook buttons in incident threads.

offer()     a firing alert with a known `runbook:` annotation gets one proposal per (runbook, vm), posted
            with [Run] [Dismiss]. No buttons if the group spans more than MAX_VMS hosts (an outage).
on_click()  only Matt's user ID; the proposal must be pending, younger than EXPIRY, its incident open,
            its alert still firing, and the incident not frozen (FREEZE_AFTER failed runs). The claim is
            one atomic UPDATE, so a replayed or double click can't run twice. Then Perimeter re-checks
            everything itself (POST /api/runbooks/run) and the bot posts the job's result in the thread.

The model never decides whether a button appears or what it targets: only the rule annotation and
the alert's `vm` label do.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from pathlib import Path

import httpx2

KNOWN = {"restart-agent": "restart Alloy on `{vm}`", "rerun-drift-check": "re-run the DNS/IPAM drift check",
         "start-guest": "start the stopped guest `{vm}`"}
PER_HOST = {"restart-agent", "start-guest"}
EXPIRY = 900           # seconds a button stays valid
MAX_VMS = 3
FREEZE_AFTER = 2       # failed runs per incident
POLL_SECONDS, POLL_LIMIT = 10, 1200
log = logging.getLogger("perimeter-discord")


def wanted(alerts: list[dict]) -> list[tuple[str, str, str, str]]:
    """(runbook, vm, vmid, fingerprint) to offer for these alerts; [] if they span more than MAX_VMS hosts.
    vmid pins the button to the alerted guest: Perimeter refuses if the vm is a different guest by then."""
    want = {}
    for a in alerts:
        rb = (a.get("annotations") or {}).get("runbook")
        if rb not in KNOWN or a.get("status") != "firing":
            continue
        labels = a.get("labels") or {}
        vm = labels.get("vm", "") if rb in PER_HOST else ""
        if rb in PER_HOST and not vm:
            continue
        want.setdefault((rb, vm), (labels.get("vmid", "") if rb in PER_HOST else "", a["fingerprint"]))
    if len({vm for _, vm in want if vm}) > MAX_VMS:
        return []
    return [(rb, vm, vmid, fp) for (rb, vm), (vmid, fp) in want.items()]


class Runbooks:
    def __init__(self, db_path: Path, discord, approver_id: str, perimeter: httpx2.Client, enabled: bool = True):
        self.path, self.discord, self.approver, self.perimeter, self.enabled = db_path, discord, approver_id, perimeter, enabled
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, incident_id INTEGER NOT NULL, "
                       "runbook TEXT NOT NULL, vm TEXT NOT NULL, fingerprint TEXT NOT NULL, created REAL NOT NULL, "
                       "state TEXT NOT NULL, thread_id TEXT NOT NULL, text TEXT NOT NULL)")
            if "vmid" not in {r[1] for r in db.execute("PRAGMA table_info(proposals)")}:  # added after OBS-13 v1
                db.execute("ALTER TABLE proposals ADD COLUMN vmid TEXT NOT NULL DEFAULT ''")

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=10)  # one per call: used from the gateway threads too

    # ── offering ────────────────────────────────────────────

    def _frozen(self, db, incident_id: int) -> bool:
        return db.execute("SELECT COUNT(*) FROM proposals WHERE incident_id=? AND state='failed'",
                          (incident_id,)).fetchone()[0] >= FREEZE_AFTER

    def offer(self, incident_id: int, thread_id: str, alerts: list[dict], now: float | None = None) -> int:
        """Post buttons for what isn't already offered. Re-offers after a button expired or a run failed
        (on Alertmanager's next repeat), never after Dismiss, success, or a freeze. Returns how many."""
        if not self.enabled:
            return 0
        now, posted = now or time.time(), 0
        with self._db() as db:
            if self._frozen(db, incident_id):
                return 0
            for rb, vm, vmid, fp in wanted(alerts):
                rows = db.execute("SELECT state, created FROM proposals WHERE incident_id=? AND runbook=? AND vm=?",
                                  (incident_id, rb, vm)).fetchall()
                live = [s for s, c in rows if s in ("approved", "ok", "dismissed") or (s == "pending" and now - c < EXPIRY)]
                if live:
                    continue
                pid = uuid.uuid4().hex[:16]
                text = f"🔧 Runbook `{rb}`: {KNOWN[rb].format(vm=vm)}? Matt only; expires in {EXPIRY // 60} min."
                db.execute("INSERT INTO proposals (id, incident_id, runbook, vm, fingerprint, created, state, thread_id, "
                           "text, vmid) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (pid, incident_id, rb, vm, fp, now, "pending", thread_id, text, vmid))
                db.commit()
                self.discord.post_buttons(thread_id, text, [(f"rb:run:{pid}", "Run", 1), (f"rb:no:{pid}", "Dismiss", 2)])
                posted += 1
        return posted

    # ── clicks (gateway thread) ─────────────────────────────

    def _stale(self, db, p: dict, now: float) -> str | None:
        if now - p["created"] >= EXPIRY:
            return "This button expired."
        row = db.execute("SELECT closed, data FROM incidents WHERE id=?", (p["incident_id"],)).fetchone()
        if not row or row[0]:
            return "The incident is closed."
        if p["fingerprint"] in json.loads(row[1]).get("resolved", []):
            return "That alert already resolved."
        if self._frozen(db, p["incident_id"]):
            return "This incident is frozen after two failed runs."
        return None

    def on_click(self, d: dict, now: float | None = None) -> None:
        cid = (d.get("data") or {}).get("custom_id", "")
        if d.get("type") != 3 or not cid.startswith("rb:"):
            return
        _, verb, pid = (cid.split(":", 2) + ["", ""])[:3]
        user = ((d.get("member") or {}).get("user") or d.get("user") or {}).get("id", "")
        if user != self.approver:  # Discord sets this on the Gateway event; a client can't forge it
            log.warning("runbook click by %s refused (not the approver)", user)
            self.discord.answer(d, 4, {"content": "Only Matt can approve runbooks.", "flags": 64})
            return
        now = now or time.time()
        with self._db() as db:
            cols = ("id", "incident_id", "runbook", "vm", "fingerprint", "created", "state", "thread_id", "text", "vmid")
            row = db.execute(f"SELECT {','.join(cols)} FROM proposals WHERE id=?", (pid,)).fetchone()
            p = dict(zip(cols, row)) if row else None
            why = "Unknown proposal." if p is None else ("Already handled." if p["state"] != "pending" else
                                                         self._stale(db, p, now))
            new = "approved" if verb == "run" else "dismissed"
            if not why and db.execute("UPDATE proposals SET state=? WHERE id=? AND state='pending'",
                                      (new, pid)).rowcount != 1:
                why = "Already handled."
            db.commit()
        if why:
            self.discord.answer(d, 7, {"content": f"{p['text'] if p else ''}\n-# {why}", "components": []})
            return
        self.discord.answer(d, 7, {"content": f"{p['text']}\n-# {new} by <@{user}>", "components": []})
        log.info("runbook %s %s on %s (proposal %s)", p["runbook"], new, p["vm"] or "-", pid)
        if verb == "run":
            self._run(p, user)

    def _set(self, pid: str, state: str) -> None:
        with self._db() as db:
            db.execute("UPDATE proposals SET state=? WHERE id=?", (state, pid))

    def _run(self, p: dict, user: str) -> None:
        name = f"`{p['runbook']}`" + (f" on `{p['vm']}`" if p["vm"] else "")
        task = "?"
        try:
            r = self.perimeter.post("/api/runbooks/run", json={"runbook": p["runbook"], "vm": p["vm"], "vmid": p["vmid"],
                                                               "proposal_id": p["id"], "approved_by": user})
            if r.status_code != 200:
                self._set(p["id"], "refused")
                self.discord.post(p["thread_id"], f"⛔ Perimeter refused {name}: {r.json().get('error', r.status_code)}")
                return
            task = r.json()["task_id"]
            for _ in range(POLL_LIMIT // POLL_SECONDS):
                time.sleep(POLL_SECONDS)
                j = self.perimeter.get(f"/api/tasks/{task}").json()
                if j.get("state") in ("SUCCESS", "FAILURE", "REVOKED"):
                    break
            res = j.get("result") if isinstance(j.get("result"), dict) else {"ok": False, "detail": f"job {j.get('state')}"}
        except Exception as exc:  # Perimeter down mid-run: say so, count it as failed
            log.exception("runbook run failed")
            res = {"ok": False, "detail": f"{type(exc).__name__} talking to Perimeter"}
        self._set(p["id"], "ok" if res.get("ok") else "failed")
        mark = "✅" if res.get("ok") else "❌"
        text = f"{mark} {name}: {res.get('detail', '')}"[:1900] + f"\n-# job {task}"
        with self._db() as db:
            if not res.get("ok") and self._frozen(db, p["incident_id"]):
                text += "\n🧊 Second failed run: no more runbook buttons on this incident."
        self.discord.post(p["thread_id"], text)
