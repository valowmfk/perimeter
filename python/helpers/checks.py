"""
Checks page (OBS-16): add or remove ping hosts and http(s) URLs in STATE_DIR/coverage.yml, the
one store /api/sd/probes reads. Ping hosts are `static` entries (method probe, kind device,
added_by checks); URLs live under `http:`. Only entries this page added can be removed here;
everything else in coverage.yml stays hand-managed.

Writes are line edits (only the page's own one-line entries are added or deleted), take an flock,
re-validate the whole file with load_coverage() and swap it in atomically. If the file changed on disk mid-edit, the write is refused.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import re
import socket
import tempfile
from urllib.parse import urlsplit

from config import cfg

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
MAX_URL = 2048
MARK = "checks"  # added_by value on static entries this page owns


class Refused(ValueError):
    """Shown to the user as is: names the field and the reason."""


def url_problem(url: str) -> str:
    """'' if the URL is acceptable without a network lookup, else why not. Also used by load_coverage."""
    if len(url) > MAX_URL:
        return f"url is longer than {MAX_URL} characters"
    try:
        u = urlsplit(url)
        u.port  # raises on a bad port
    except ValueError:
        return "url is not a valid URL"
    if u.scheme not in ("http", "https"):
        return "url must start with http:// or https://"
    if u.username is not None or u.password is not None:
        return "url must not contain a username or password"
    if not u.hostname:
        return "url has no hostname"
    return ""


def _resolves(host: str) -> bool:
    try:
        return bool(socket.getaddrinfo(host, None))
    except (socket.gaierror, UnicodeError):
        return False


def _secret_rule(text: str) -> str:
    from helpers.handoffs import RULES
    return next((rule for rule, pat in RULES if rule != "vendor_material" and pat.search(text)), "")


def _check_common(cov: dict, name: str, severity: str) -> None:
    if not NAME.match(name or ""):
        raise Refused("name: lowercase letters, digits and '-', up to 63 characters")
    taken = ({g["vm"] for g in cov["guests"].values() if g.get("vm")} | {h["name"] for h in cov["static"]}
             | {c["name"] for c in cov["http"]})
    if name in taken:
        raise Refused(f"name: {name} is already used by a host or check")
    if severity not in ("warning", "critical"):
        raise Refused("severity: must be warning or critical")


def probe_status() -> tuple[dict, str]:
    """({(probe, vm): "up"|"down"}, error) from Prometheus' latest probe_success. Anything missing,
    stale or unreadable is simply absent: the page shows it as unknown, never as up."""
    if not cfg.PROMETHEUS_URL:
        return {}, "PERIMETER_PROMETHEUS_URL not set"
    import requests
    try:
        r = requests.get(f"{cfg.PROMETHEUS_URL.rstrip('/')}/api/v1/query", timeout=4,
                         params={"query": 'probe_success{job=~"probe-icmp|probe-http"}'})
        r.raise_for_status()
        rows = r.json()["data"]["result"]
    except (requests.RequestException, ValueError, KeyError, TypeError) as e:
        return {}, f"Prometheus unreachable: {type(e).__name__}"
    out = {}
    for row in rows:
        m, v = row.get("metric", {}), row.get("value", [None, None])[1]
        key = (m.get("probe"), m.get("vm"))
        if v in ("0", "1") and out.get(key) != "down":  # duplicate series: any failure wins
            out[key] = "up" if v == "1" else "down"
    return out, ""


def list_checks() -> dict:
    from routes.sd_bp import load_coverage
    cov = load_coverage()
    status, error = probe_status()
    ping = [{"name": h["name"], "address": h["address"], "severity": h.get("severity", ""),
             "kind": h.get("kind", ""), "method": h["method"], "editable": h.get("added_by") == MARK,
             "status": status.get(("icmp", h["name"]), "unknown")}
            for h in cov["static"]]
    http = [{"name": c["name"], "url": c["url"], "severity": c["severity"], "editable": True,
             "status": status.get(("http", c["name"]), "unknown")} for c in cov["http"]]
    return {"ping": ping, "http": http, "status_error": error}


def add_ping(name: str, address: str, severity: str) -> dict:
    name, address = (name or "").strip(), (address or "").strip()

    def change(lines, cov):
        _check_common(cov, name, severity)
        try:
            ipaddress.IPv4Address(address)
        except ValueError:
            if not HOST.match(address):
                raise Refused("address: an IPv4 address or a hostname") from None
            if not _resolves(address):
                raise Refused(f"address: {address} does not resolve") from None
        if address in {h["address"] for h in cov["static"]}:
            raise Refused(f"address: {address} is already a ping host")
        entry = {"name": name, "address": address, "kind": "device", "method": "probe",
                 "bucket": "monitored", "severity": severity, "added_by": MARK}
        _append(lines, "static", entry)
        return entry
    return _edit(change)


def add_http(name: str, url: str, severity: str) -> dict:
    name, url = (name or "").strip(), (url or "").strip()

    def change(lines, cov):
        _check_common(cov, name, severity)
        bad = url_problem(url)
        if bad:
            raise Refused(bad)
        rule = _secret_rule(url)
        if rule:
            raise Refused(f"url matches the {rule} rule: never put credentials in a check URL")
        if url in {c["url"] for c in cov["http"]}:
            raise Refused("url: already checked")
        host = urlsplit(url).hostname
        if not _resolves(host):
            raise Refused(f"url: {host} does not resolve")
        entry = {"name": name, "url": url, "severity": severity}
        _append(lines, "http", entry)
        return entry
    return _edit(change)


def remove(name: str) -> dict:
    def change(lines, cov):
        for key in ("http", "static"):
            start, end = _span(lines, key)
            for i in range(start + 1, end):
                e = _entry(lines[i])
                if e and e.get("name") == name:
                    if key == "static" and e.get("added_by") != MARK:
                        break
                    del lines[i]
                    return {"type": "http" if key == "http" else "ping", **e}
        if any(h["name"] == name for h in cov["static"]) or any(c["name"] == name for c in cov["http"]):
            raise Refused(f"{name} is managed by hand in coverage.yml")
        raise Refused(f"{name}: no such check")
    return _edit(change)


# Line edits, not a YAML re-dump: every byte this page didn't write (Matt's alignment, comments,
# notes) stays as it is. Entries are one flow line each, like the rest of the file.

def _line(indent: str, d: dict) -> str:
    return indent + "- {" + ", ".join(f"{k}: {json.dumps(v) if k == 'url' else v}" for k, v in d.items()) + "}\n"


def _entry(line: str):
    """The dict on a one-line '- {...}' item, else None."""
    t = line.strip()
    if not t.startswith("- {"):
        return None
    from ruamel.yaml import YAML
    try:
        d = YAML(typ="safe").load(t[2:])
    except Exception:  # noqa: BLE001  not a one-line entry
        return None
    return d if isinstance(d, dict) else None


def _span(lines, key):
    """(index of the 'key:' line, index of the next top-level line); (-1, -1) if absent."""
    pat = re.compile(rf"^{key}:\s*(#.*)?$")
    for i, line in enumerate(lines):
        if pat.match(line):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].strip() and not lines[j][0].isspace()
                        and not lines[j].startswith("#")), len(lines))
            return i, end
        if re.match(rf"^{key}:", line):
            raise Refused(f"coverage.yml '{key}:' is not a block list; edit it by hand")
    return -1, -1


def _append(lines, key, entry):
    start, end = _span(lines, key)
    if start < 0:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += ["\n", f"{key}:\n", _line("  ", entry)]
        return
    items = [i for i in range(start + 1, end) if lines[i].lstrip().startswith("- ")]
    indent = re.match(r"\s*", lines[items[0]]).group() if items else "  "
    last = max([i for i in range(start + 1, end) if lines[i].strip() and not lines[i].lstrip().startswith("#")],
               default=start)
    lines.insert(last + 1, _line(indent, entry))


def _edit(change):
    """Run change(lines, cov) on coverage.yml under an flock; write only if the whole result
    validates and the file didn't change since it was read."""
    from ruamel.yaml.error import YAMLError
    from routes.sd_bp import load_coverage

    path = str(cfg.COVERAGE_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                before = f.read()
        except FileNotFoundError:
            before = None
        cov = load_coverage(path)  # a broken file refuses the edit (ValueError) instead of being overwritten
        lines = (before or "").splitlines(keepends=True)
        result = change(lines, cov)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".coverage.yml.")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("".join(lines))
            os.chmod(tmp, os.stat(path).st_mode & 0o777 if before is not None else 0o640)
            try:
                load_coverage(tmp)
            except YAMLError as e:
                raise ValueError(f"result would not parse: {e}") from None
            try:
                with open(path) as f:
                    now = f.read()
            except FileNotFoundError:
                now = None
            if now != before:
                raise Refused("coverage.yml changed on disk while saving; nothing saved, try again")
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
    return result
