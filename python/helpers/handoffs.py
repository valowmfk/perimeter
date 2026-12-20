"""
OBS-14 handoff record: messages between the agents (q, perimeter) through Perimeter's MCP endpoint.

A handoff is a message, never a command: a reader acts on one only when Matt asks, and shows him
what it will do first. The sender comes from the caller's MCP token, never from the body.
Append-only: no edit, no delete. The only change after posting is open -> acked, once, by the recipient.
Every text field is checked for secrets and vendor material; a hit refuses the call, names the rule,
and never echoes the match. Matt sees everything on the Brief page and in the AUDIT lines.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time

from config import cfg

AGENTS = {"claude-415": "perimeter", "q": "q"}   # MCP client name -> agent name
DAILY_CAP = 50
LIMITS = {"topic": 40, "title": 200, "body": 16 * 1024, "ack_note": 2048}
MAX_REFS, MAX_REF_LEN = 20, 200

RULES = [  # (name, pattern): any hit in any text field refuses the call
    ("grafana_token", re.compile(r"glsa_\w+")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]+|github_pat_\w+")),
    ("slack_token", re.compile(r"xox[abprs]-")),
    ("discord_webhook", re.compile(r"(?i)discord(?:app)?\.com/api/webhooks/")),
    ("discord_bot_token", re.compile(r"[A-Za-z\d_-]{24,28}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("age_secret_key", re.compile(r"AGE-SECRET-KEY-1")),
    ("anthropic_key", re.compile(r"sk-ant-")),
    ("proxmox_token", re.compile(r"PVEAPIToken=")),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("vendor_material", re.compile(r"(?i)a10networks|aifirewall|qgateway|qgw|axapi")),
]


class Refused(ValueError):
    """A post/ack the rules don't allow; the message is safe to show (never contains the match)."""


def _db() -> sqlite3.Connection:
    path = cfg.STATE_DIR / "state" / "handoffs.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE IF NOT EXISTS handoffs (id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, "
               "recipient TEXT NOT NULL, topic TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, "
               "refs TEXT NOT NULL, reply_to INTEGER, status TEXT NOT NULL, ack_note TEXT, "
               "created_at REAL NOT NULL, acked_at REAL)")
    return db


def check_text(**fields) -> None:
    """Refuse on a length limit or any rule hit. Names the field and rule, never the matched text."""
    for name, value in fields.items():
        if name in LIMITS and len(value) > LIMITS[name]:
            raise Refused(f"{name} is longer than {LIMITS[name]} characters")
        for rule, pat in RULES:
            if pat.search(value):
                raise Refused(f"{name} matches the {rule} rule")


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["from"], d["to"] = d.pop("sender"), d.pop("recipient")
    d["refs"] = json.loads(d["refs"])
    return d


def post(sender: str, to: str, topic: str, title: str, body: str, refs=None, reply_to=None) -> dict:
    refs = refs or []
    if to not in AGENTS.values() or to == sender:
        raise Refused(f"to must be one of {sorted(set(AGENTS.values()) - {sender})}")
    if not all(isinstance(x, str) and x.strip() for x in (topic, title, body)):
        raise Refused("topic, title and body are required")
    if not isinstance(refs, list) or len(refs) > MAX_REFS or \
            not all(isinstance(r, str) and len(r) <= MAX_REF_LEN for r in refs):
        raise Refused(f"refs must be a list of at most {MAX_REFS} strings of at most {MAX_REF_LEN} characters")
    check_text(topic=topic, title=title, body=body, **{f"refs[{i}]": r for i, r in enumerate(refs)})
    now = time.time()
    with _db() as db:
        if reply_to is not None and not db.execute("SELECT 1 FROM handoffs WHERE id=?", (reply_to,)).fetchone():
            raise Refused(f"reply_to {reply_to} doesn't exist")
        if db.execute("SELECT COUNT(*) FROM handoffs WHERE sender=? AND created_at>?",
                      (sender, now - 86400)).fetchone()[0] >= DAILY_CAP:
            raise Refused(f"{sender} already posted {DAILY_CAP} handoffs in the last 24h")
        cur = db.execute("INSERT INTO handoffs (sender, recipient, topic, title, body, refs, reply_to, status, "
                         "created_at) VALUES (?,?,?,?,?,?,?,'open',?)",
                         (sender, to, topic, title, body, json.dumps(refs), reply_to, now))
        return {"id": cur.lastrowid, "from": sender, "to": to, "topic": topic, "status": "open"}


def list_(to=None, status=None, topic=None, limit=50) -> list[dict]:
    q, args = "SELECT * FROM handoffs WHERE 1=1", []
    for col, val in (("recipient", to), ("status", status), ("topic", topic)):
        if val:
            q += f" AND {col}=?"
            args.append(val)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit or 50), 50)))
    with _db() as db:
        return [_row(r) for r in db.execute(q, args)]


def ack(agent: str, id: int, note: str = "") -> dict:
    check_text(ack_note=note or "")
    with _db() as db:
        r = db.execute("SELECT * FROM handoffs WHERE id=?", (id,)).fetchone()
        if not r:
            raise Refused(f"handoff {id} doesn't exist")
        if r["recipient"] != agent:
            raise Refused(f"only the recipient ({r['recipient']}) can ack handoff {id}")
        if db.execute("UPDATE handoffs SET status='acked', ack_note=?, acked_at=? WHERE id=? AND status='open'",
                      (note or "", time.time(), id)).rowcount != 1:
            raise Refused(f"handoff {id} is already acked")
        return {"id": id, "from": r["sender"], "to": agent, "topic": r["topic"], "status": "acked"}


def for_brief(acked: int = 20) -> dict:
    """Brief page: every open handoff, then the newest acked ones."""
    with _db() as db:
        open_ = [_row(r) for r in db.execute("SELECT * FROM handoffs WHERE status='open' ORDER BY id DESC")]
        done = [_row(r) for r in db.execute("SELECT * FROM handoffs WHERE status='acked' ORDER BY id DESC LIMIT ?",
                                            (acked,))]
    return {"open": open_, "acked": done}
