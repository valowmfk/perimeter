"""
Node update drift for Perimeter's Updates page (node track, OBSERVE side).

Phase 1 is read-only observation:
  * trigger_check() launches the read-only `updates-check.yml` play through the
    EXISTING run_playbook Celery task (no new execution path).
  * get_status() reads the per-host JSON fragments that play writes to
    state/node_update_status/ and returns them for the dashboard.

Actual patching (running 01-linux-updates.yml / k3s-updates.yml) is the execute
path and arrives in Phase 2 — intentionally not here.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone

from config import cfg

SSH_KEY = "~/.ssh/ansible_perimeter"

CHECK_PLAYBOOK = str(cfg.PLAYBOOK_DIR / "updates-check.yml")
STATUS_DIR = cfg.STATE_DIR / "state" / "node_update_status"
DEFAULT_INVENTORY = str(cfg.INVENTORY_DIR / "inventory.yml")

K3S_GROUP = "k8s_linux"


def playbook_for_group(group: str):
    """(playbook, None) or (None, error). k3s nodes only ever get the drain + serial:1
    playbook, so a group that reaches them through children (e.g. production) is refused:
    01-linux-updates would patch and reboot them in parallel, under another group's lock."""
    from pathlib import Path
    from utils.inventory_yaml import group_hosts

    if group == K3S_GROUP:
        return "k3s-updates.yml", None
    inv = Path(DEFAULT_INVENTORY)
    if group == "all" or group_hosts(group, inv) & group_hosts(K3S_GROUP, inv):
        return None, f"group '{group}' includes the k3s nodes; update {K3S_GROUP} on its own"
    return "01-linux-updates.yml", None
# Default scope for Phase 1: the k3s control-plane group (k8s01-03).
DEFAULT_GROUP = "k8s_linux"


def trigger_check(group: str = DEFAULT_GROUP, inventory: str | None = None):
    """
    Launch the read-only drift check as a Celery task. Returns the AsyncResult
    so the route can hand back a session_id + stream URL (reusing the unified
    task stream).
    """
    from tasks.workflows import run_playbook as run_playbook_task

    inventory_path = inventory or DEFAULT_INVENTORY
    return run_playbook_task.delay(
        playbook_path=CHECK_PLAYBOOK,
        inventory_path=inventory_path,
        group=group or "",
        verbosity="",
    )


def get_status() -> dict:
    """
    Read all per-host drift fragments. Returns:
        {"nodes": [...], "last_checked": "<iso8601 or None>"}
    Empty/no directory yet → empty list (dashboard shows "run a check").
    """
    nodes: list[dict] = []
    last_checked: str | None = None

    if not STATUS_DIR.is_dir():
        return {"nodes": nodes, "last_checked": None}

    for entry in sorted(os.listdir(STATUS_DIR)):
        if not entry.endswith(".json"):
            continue
        try:
            with open(STATUS_DIR / entry, "r") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        nodes.append(data)
        ts = data.get("checked_at")
        if ts and (last_checked is None or ts > last_checked):
            last_checked = ts

    nodes.sort(key=lambda n: n.get("host", ""))
    return {"nodes": nodes, "last_checked": last_checked}


# ── Synchronous drift snapshot (used around a patch run, Phase 2) ──

def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_check_sync(group: str = DEFAULT_GROUP, timeout: int = 300) -> dict:
    """Run the read-only drift check synchronously and return get_status().

    Best-effort: used to snapshot kernels immediately before/after a patch run.
    Never raises — a failed snapshot must not fail the patch run.
    """
    cmd = ["ansible-playbook", "-i", DEFAULT_INVENTORY,
           "--private-key", os.path.expanduser(SSH_KEY), CHECK_PLAYBOOK]
    if group:
        cmd += ["-l", group]
    try:
        subprocess.run(cmd, cwd=str(cfg.ROOT_DIR), timeout=timeout,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except Exception:
        pass
    return get_status()


def kernels_since(iso_ts: str) -> dict:
    """{host: kernel} for fragments checked at/after iso_ts (the hosts a
    run_check_sync just refreshed), so stale fragments from other groups are
    excluded."""
    out: dict[str, str] = {}
    for n in get_status().get("nodes", []):
        ca = n.get("checked_at")
        if ca and iso_ts and ca >= iso_ts:
            out[n["host"]] = n.get("kernel")
    return out
