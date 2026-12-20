"""
OBS-13 runbooks: fixed fixes Matt approves with a Discord button.

  bot/ (button click, Matt's user ID) -> POST /api/runbooks/run -> Celery perimeter.run_runbook

A rule offers one with a `runbook: <id>` annotation. The id picks code in this file; the only
input from the alert is the `vm` label, and it must match a host Perimeter monitors. Nothing from
an alert or the model is ever executed.

Hard limits, enforced here and not only in the bot: no deletes; no network, HA, storage or
cluster changes; k3s nodes and BTC (1001) excluded; templates and HA-managed or locked guests never started; one run at a time;
a cooldown per runbook and target; at most DAILY_CAP runs a day; PERIMETER_RUNBOOKS_ENABLED=0
refuses everything.
"""

from __future__ import annotations

import os
import subprocess
import time

import redis
import requests

from axapi.utils import qlog
from config import cfg

COMPONENT = "RUNBOOK"
LOCK_KEY = "perimeter:runbook:lock"            # one run at a time, cluster-wide
LOCK_TTL = 900                                 # above the longest run (restart + 5 min verify)
COOLDOWN_KEY = "perimeter:runbook:cooldown:{}:{}"
PROPOSAL_KEY = "perimeter:runbook:proposal:{}"  # a proposal id runs once, ever
COUNT_KEY = "perimeter:runbook:count:{}"        # per UTC day
DAILY_CAP = 10
EXCLUDED_VMIDS = {"1001"}                       # BTC: never touched by anything
READY_TIMEOUT = 300
SSH_KEY = "~/.ssh/ansible_perimeter"

START_TIMEOUT = 120
# id -> (per-host target?, cooldown seconds)
RUNBOOKS = {
    "restart-agent": (True, 1800),
    "rerun-drift-check": (False, 3600),
    "start-guest": (True, 3600),
}


def _redis():
    return redis.Redis.from_url(cfg.REDIS_URL)


def _host(vm: str) -> dict | None:
    """The /api/sd/hosts entry for this vm (what Prometheus scrapes), else None."""
    from routes.sd_bp import sd_targets
    return next((e for e in sd_targets() if e["labels"]["vm"] == vm), None)


def refuse_reason(runbook: str, vm: str, approved_by: str, vmid: str = "") -> str | None:
    """Why this run may not start (checked before anything is reserved), else None.
    `vmid` is the alert's vmid as the button recorded it: when given, the vm must still be that guest
    (a guest re-created under the same name gets a new vmid and is refused)."""
    if not cfg.RUNBOOKS_ENABLED:
        return "runbooks are disabled (PERIMETER_RUNBOOKS_ENABLED=0)"
    if not cfg.DISCORD_APPROVER_ID or approved_by != cfg.DISCORD_APPROVER_ID:
        return "approver is not allowed"
    if runbook not in RUNBOOKS:
        return f"unknown runbook {runbook!r}"
    if runbook == "start-guest":
        if not vm:
            return "a vm is required"
        h, _, why = _guest(vm)
        now = h["vmid"] if h else ""
    elif RUNBOOKS[runbook][0]:
        h = _host(vm) if vm else None
        if h is None:
            return f"{vm!r} is not a host Perimeter monitors"
        now = h["labels"].get("vmid", "")
        why = f"{vm} is excluded from runbooks" if now in EXCLUDED_VMIDS else None
    else:
        return None
    if not why and vmid and now != vmid:
        why = f"{vm} is now vmid {now or '?'}, not {vmid} as alerted: not the same guest"
    return why


def _k3s_nodes() -> set:
    from helpers.node_updates import K3S_GROUP
    from utils.inventory_yaml import group_hosts
    try:
        return {f.split(".")[0] for f in group_hosts(K3S_GROUP)}
    except FileNotFoundError:
        return set()


def _guest(vm: str) -> tuple[dict | None, dict | None, str | None]:
    """(perimeter_host_info labels, Proxmox resource, refusal) for the one guest with this vm label:
    the same mapping the ProxmoxGuestUnexpectedlyStopped alert's labels come from."""
    from helpers.coverage import build_hosts, perimeter_vmids
    from routes.sd_bp import load_coverage
    from routes.shared import cluster_vm_health
    res = cluster_vm_health(detail=True)
    if not res:
        return None, None, "Proxmox unreachable"
    hits = [h for h in build_hosts(load_coverage(), res, perimeter_vmids(), {}) if h["vm"] == vm and h["vmid"]]
    if len(hits) != 1:
        return None, None, f"{vm!r} matches {len(hits)} Proxmox guests, need exactly 1"
    h, r = hits[0], res[int(hits[0]["vmid"])]
    if h["vmid"] in EXCLUDED_VMIDS or vm in _k3s_nodes():
        return h, r, f"{vm} is excluded from runbooks"
    if r.get("template"):
        return h, r, f"{vm} is a template"
    return h, r, None


def reserve(runbook: str, vm: str, proposal_id: str) -> tuple[str | None, str]:
    """Take the global lock, then mark the proposal used, start the cooldown and count the run.
    Returns (lock token, "") or (None, why not). The task releases the lock when it ends."""
    import uuid
    r, token = _redis(), uuid.uuid4().hex
    if not r.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL):
        return None, "another runbook is running"
    target = vm if RUNBOOKS[runbook][0] else "-"
    why = ""
    if not r.set(PROPOSAL_KEY.format(proposal_id), "1", nx=True, ex=30 * 86400):
        why = "this proposal already ran"
    elif not r.set(COOLDOWN_KEY.format(runbook, target), "1", nx=True, ex=RUNBOOKS[runbook][1]):
        why = f"{runbook} on {target} is cooling down"
    else:
        day = COUNT_KEY.format(time.strftime("%Y-%m-%d", time.gmtime()))
        count = r.incr(day)
        r.expire(day, 2 * 86400)
        if count > DAILY_CAP:
            why = f"daily cap of {DAILY_CAP} runs reached"
    if why:
        release(token)
        return None, why
    return token, ""


def release(token: str) -> None:
    """Delete the lock only if this run still owns it."""
    _redis().eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0",
                  1, LOCK_KEY, token)


# ── the runbooks ─────────────────────────────────────────────

def _ready(url: str) -> bool:
    try:
        return requests.get(url, timeout=5).status_code == 200
    except requests.RequestException:
        return False


def _ansible(host: str, module: str, args: str) -> subprocess.CompletedProcess:
    from helpers.node_updates import DEFAULT_INVENTORY
    env = {**os.environ, "ANSIBLE_CONFIG": str(cfg.ROOT_DIR / "ansible.cfg")}
    cmd = ["ansible", host, "-i", DEFAULT_INVENTORY, "--private-key", os.path.expanduser(SSH_KEY),
           "-b", "-m", module, "-a", args]
    qlog(COMPONENT, " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(cfg.ROOT_DIR), env=env)


def _tail(text: str, n: int = 30) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def restart_agent(vm: str) -> dict:
    """`systemctl restart alloy` on one host, then wait for Alloy's ready endpoint (what Prometheus scrapes)."""
    from routes.shared import cluster_vm_health
    h = _host(vm)
    if h is None:
        return {"ok": False, "detail": f"{vm} is no longer a monitored host"}
    target = h["targets"][0]                   # fqdn:12345
    host = target.rsplit(":", 1)[0]
    vmid = h["labels"].get("vmid")
    if vmid:
        state = (cluster_vm_health().get(int(vmid)) or {}).get("status", "unknown")
        if state != "running":
            return {"ok": False, "detail": f"guest is {state}, not running: restarting Alloy can't help"}
    url = f"http://{target}/-/ready"
    if _ready(url):
        return {"ok": True, "detail": "Alloy already answers on :12345; nothing restarted"}
    p = _ansible(host, "ansible.builtin.systemd_service", "name=alloy state=restarted")
    if p.returncode != 0 or f"{host} | CHANGED" not in p.stdout:  # rc is 0 when no host matched
        return {"ok": False, "detail": "restart failed:\n" + _tail(p.stdout + p.stderr, 15)}
    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        if _ready(url):
            return {"ok": True, "detail": "alloy restarted; :12345/-/ready answers"}
        time.sleep(10)
    j = _ansible(host, "ansible.builtin.command", "journalctl -u alloy -n 30 --no-pager")
    return {"ok": False, "detail": f"alloy restarted but :12345 not ready after {READY_TIMEOUT}s. "
                                   f"Last journal lines:\n{_tail(j.stdout)}"}


def rerun_drift_check(vm: str) -> dict:
    """Run the (read-only) DNS/IPAM drift check now; ok once both checks read their source."""
    from helpers import drift
    summary = drift.check()
    bad = [k for k, v in summary.items() if v == "unreadable"]
    if bad:
        return {"ok": False, "detail": f"drift check ran but couldn't read: {', '.join(bad)}"}
    return {"ok": True, "detail": "drift check ok: " + ", ".join(f"{k} {v} items" for k, v in summary.items())}


def _pm(method: str, path: str) -> dict:
    from routes.shared import PM_API_URL, pm_headers
    r = requests.request(method, f"{PM_API_URL}{path}", headers=pm_headers(), verify=False, timeout=15)
    r.raise_for_status()
    return r.json().get("data") or {}


def start_guest(vm: str) -> dict:
    """Start one stopped guest via the Proxmox API; verify it runs (and, for an Alloy host, reports)."""
    h, r, why = _guest(vm)
    if why:
        return {"ok": False, "detail": why}
    base = f"/nodes/{r['node']}/{r['type']}/{h['vmid']}/status"
    st = _pm("GET", f"{base}/current")
    if st.get("status") == "running":
        return {"ok": True, "detail": "already running; nothing started"}
    if st.get("status") != "stopped":
        return {"ok": False, "detail": f"guest is {st.get('status')!r}, not stopped"}
    if st.get("lock"):
        return {"ok": False, "detail": f"guest is locked ({st['lock']}, e.g. a backup); not starting it"}
    if (st.get("ha") or {}).get("managed"):
        return {"ok": False, "detail": "guest is HA-managed: HA decides, not a runbook"}
    qlog(COMPONENT, f"starting {r['type']} {h['vmid']} ({vm}) on {r['node']}")
    _pm("POST", f"{base}/start")
    deadline = time.time() + START_TIMEOUT
    while _pm("GET", f"{base}/current").get("status") != "running":
        if time.time() > deadline:
            return {"ok": False, "detail": f"start requested but not running after {START_TIMEOUT}s"}
        time.sleep(5)
    sd = _host(vm)
    if not sd:  # appliances, LXCs, hosts without Alloy: Proxmox's state is the check
        return {"ok": True, "detail": f"{r['type']} {h['vmid']} started and running (no Alloy to check)"}
    url = f"http://{sd['targets'][0]}/-/ready"
    deadline = time.time() + READY_TIMEOUT * 2
    while time.time() < deadline:
        if _ready(url):
            return {"ok": True, "detail": f"{r['type']} {h['vmid']} started; Alloy answers on :12345"}
        time.sleep(10)
    return {"ok": False, "detail": f"started and running, but Alloy not ready after {READY_TIMEOUT * 2}s"}


ACTIONS = {"restart-agent": restart_agent, "rerun-drift-check": rerun_drift_check, "start-guest": start_guest}
