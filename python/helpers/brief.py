"""
Brief page backend: a read-only client for the cluster's qbrain API (CON-3b).

GET  <BRIEF_API_URL>/api/brief/latest      -> {"schema_version", "record"}
GET  <BRIEF_API_URL>/api/brief/history?n=N -> {"schema_version", "records": [...]}, newest first, N <= 14
POST <BRIEF_API_URL>/api/brief/run         -> 202 started, 409 already running, 429 used < 15 min ago

Auth: "Authorization: Bearer <token>". The token is a root-owned file that systemd hands to
the service (LoadCredential=qbrain-api-token:...), so it is read from $CREDENTIALS_DIRECTORY.
If the API fails the page says so: there is deliberately no fallback to a local qbrain copy,
which would hide the failure. Discord posting is n8n's job now, not Perimeter's.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

import requests

from config import cfg

HISTORY_N = 14  # the API's maximum
TIMEOUT = 10
TS_RE = re.compile(r"^\d{8}T\d{6}Z$")
CREDENTIAL = "qbrain-api-token"

RUN_MESSAGES = {
    202: "qbrain started",
    409: "A brief is already running",
    429: "Run now was used less than 15 minutes ago",
}


class BriefApiError(Exception):
    """The qbrain API could not be used; the message is shown on the page."""


def _token() -> str:
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    try:
        tok = (Path(d) / CREDENTIAL).read_text().strip() if d else ""
    except OSError:
        tok = ""
    if not tok:
        raise BriefApiError(f"brief API token not configured (systemd credential {CREDENTIAL})")
    return tok


def _call(method: str, path: str, **kw) -> requests.Response:
    if not cfg.BRIEF_API_URL:
        raise BriefApiError("PERIMETER_BRIEF_API_URL not set")
    try:
        return requests.request(method, cfg.BRIEF_API_URL + path, timeout=TIMEOUT,
                                headers={"Authorization": f"Bearer {_token()}"}, **kw)
    except requests.RequestException as e:
        raise BriefApiError(f"brief API unreachable: {type(e).__name__}") from e


def _get(path: str, key: str, **params):
    r = _call("GET", path, params=params)
    if r.status_code != 200:
        raise BriefApiError(f"brief API returned HTTP {r.status_code}")
    try:
        return r.json()[key]
    except (ValueError, KeyError, TypeError) as e:
        raise BriefApiError(f"brief API sent an unexpected response (no '{key}')") from e


def _ts(s: str | None) -> datetime | None:
    try:
        return datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def latest(now: datetime | None = None) -> dict:
    """The newest record plus age_hours. Raises BriefApiError."""
    d = _get("/api/brief/latest", "record")
    if not isinstance(d, dict):
        raise BriefApiError("brief API sent no record")
    gen = _ts(d.get("generated_at"))
    d["age_hours"] = None if gen is None else round(((now or datetime.now(timezone.utc)) - gen).total_seconds() / 3600, 1)
    return d


def _records() -> list[dict]:
    recs = _get("/api/brief/history", "records", n=HISTORY_N)
    return [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []


def history() -> list[dict]:
    """Newest first, summary fields only. Raises BriefApiError."""
    out = []
    for d in _records():
        b = d.get("brief") or {}
        out.append({
            "generated_at": d.get("generated_at"), "ok": bool(d.get("ok")), "error": d.get("error"),
            "status": b.get("status"), "headline": b.get("headline"),
            "attention": len(b.get("attention") or []),
        })
    return out


def get(ts: str) -> dict | None:
    """One past record (from the last HISTORY_N), or None. Raises BriefApiError."""
    if not TS_RE.match(ts or ""):
        return None
    return next((d for d in _records() if d.get("generated_at") == ts), None)


def start_run() -> tuple[int, str]:
    """(HTTP status to hand the page, message). Raises BriefApiError if the API can't be reached."""
    r = _call("POST", "/api/brief/run")
    return r.status_code, RUN_MESSAGES.get(r.status_code, f"brief API returned HTTP {r.status_code}")
