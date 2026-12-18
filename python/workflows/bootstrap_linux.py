#!/usr/bin/env python3

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

# ──────────────────────────────────────────────
# Ensure python/ is on sys.path
# ──────────────────────────────────────────────
THIS_FILE = Path(__file__).resolve()
PYTHON_DIR = THIS_FILE.parent.parent
ROOT_DIR = PYTHON_DIR.parent

if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

# ──────────────────────────────────────────────
# Internal imports (AFTER sys.path setup)
# ──────────────────────────────────────────────
from axapi.utils import qlog, qlog_success, qlog_warning, qlog_error  # type: ignore
from utils.qlog import init_correlation_id_from_env
from utils.ssh_waiter import wait_for_ssh as _shared_wait_for_ssh
from config import cfg

COMPONENT = "LINUX-BOOT"

INVENTORY_YML = cfg.INVENTORY_DIR / "inventory.yml"
BOOTSTRAP_PLAYBOOK = ROOT_DIR / "playbooks" / "01-linux-bootstrap.yml"
ALLOY_PLAYBOOK = ROOT_DIR / "playbooks" / "deploy-alloy.yml"
HOST_UPDATES_PLAYBOOK = ROOT_DIR / "playbooks" / "deploy-host-updates.yml"
ANSIBLE_CFG = ROOT_DIR / "ansible.cfg"
SSH_KEY = Path(os.getenv("PERIMETER_SSH_KEY", os.path.expanduser("~/.ssh/ansible_perimeter")))

DEFAULT_SSH_TIMEOUT = 600


# ─────────────────────────────
# SSH wait helper
# ─────────────────────────────

def wait_for_ssh(host: str, port: int = 22, timeout: int = DEFAULT_SSH_TIMEOUT) -> bool:
    """Wait for SSH port to be available. Delegates to shared helper."""
    return _shared_wait_for_ssh(host, port=port, timeout=timeout, component=COMPONENT)


# ─────────────────────────────
# Ansible bootstrap
# ─────────────────────────────

def run_ansible_bootstrap(hostname: str, playbook: Path = BOOTSTRAP_PLAYBOOK) -> int:
    """
    Run Ansible bootstrap playbook for target host.

    Args:
        hostname: Target hostname (must exist in inventory)

    Returns:
        0 on success, 1 on failure
    """
    if not playbook.exists():
        qlog_error(COMPONENT, f"Playbook not found: {playbook}")
        return 1

    if not INVENTORY_YML.exists():
        qlog_error(COMPONENT, f"Inventory not found: {INVENTORY_YML}")
        return 1

    qlog(COMPONENT, f"Running {playbook.name} for {hostname}...")

    env = os.environ.copy()
    if ANSIBLE_CFG.exists():
        env["ANSIBLE_CONFIG"] = str(ANSIBLE_CFG)

    # Force ANSI color output for live streaming
    env["ANSIBLE_FORCE_COLOR"] = "1"
    env["ANSIBLE_STDOUT_CALLBACK"] = "default"

    result = subprocess.run(
        [
            "ansible-playbook",
            "-i", str(INVENTORY_YML),
            str(playbook),
            "--limit", hostname,
        ],
        env=env,
        # Don't capture - let output stream directly to parent stdout
        stdout=None,
        stderr=None,
        text=True,
    )

    if result.returncode != 0:
        qlog_error(COMPONENT, f"{playbook.name} failed for {hostname}")
        return 1

    qlog_success(COMPONENT, f"{playbook.name} completed for {hostname}")
    return 0


# ─────────────────────────────
# Main bootstrap orchestration
# ─────────────────────────────

def run_linux_bootstrap(hostname: str, ip: str) -> int:
    """
    Bootstrap Linux VM:
    1. Wait for SSH availability
    2. Run Ansible bootstrap playbook

    Args:
        hostname: Target hostname
        ip: Target IP address

    Returns:
        0 on success, 1 on failure
    """
    qlog(COMPONENT, f"Bootstrap for Linux VM {hostname} ({ip}) started")

    # Wait for SSH
    if not wait_for_ssh(ip):
        qlog_error(COMPONENT, f"SSH timeout for {hostname} ({ip})")
        return 1

    # Additional sleep for cloud-init to settle
    qlog(COMPONENT, "Waiting 10s for cloud-init to settle...")
    time.sleep(10)

    # Run Ansible
    rc = run_ansible_bootstrap(hostname)

    if rc == 0:
        qlog_success(COMPONENT, f"Bootstrap completed for {hostname} ({ip})")
        _deploy_monitoring(hostname)
    else:
        qlog_error(COMPONENT, f"Bootstrap failed for {hostname} ({ip})")

    return rc


def _deploy_monitoring(hostname: str) -> None:
    """Install Grafana Alloy (host metrics + journal to Loki), then the pending-update
    collector that writes into Alloy's textfile dir, when monitoring is set up.

    Non-fatal: the VM is usable without it, and it is already in /api/sd/hosts, so a
    failed install shows up as a down target in Prometheus.
    """
    if not os.environ.get("PERIMETER_LOKI_PUSH_PASSWORD"):
        qlog(COMPONENT, "Monitoring not configured (no PERIMETER_LOKI_PUSH_PASSWORD) — skipping Alloy")
        return
    if run_ansible_bootstrap(hostname, ALLOY_PLAYBOOK) != 0:
        qlog_warning(COMPONENT, f"Alloy install failed for {hostname} — VM is up; re-run playbooks/deploy-alloy.yml -l {hostname}")
        return
    if run_ansible_bootstrap(hostname, HOST_UPDATES_PLAYBOOK) != 0:
        qlog_warning(COMPONENT, f"Update-metrics collector failed for {hostname} — re-run playbooks/deploy-host-updates.yml -l {hostname}")


def main() -> int:
    """CLI entrypoint."""
    init_correlation_id_from_env()

    if len(sys.argv) < 3:
        qlog_error(COMPONENT, "Usage: bootstrap_linux.py HOSTNAME IP")
        return 1

    hostname = sys.argv[1]
    ip = sys.argv[2]

    return run_linux_bootstrap(hostname, ip)


if __name__ == "__main__":
    sys.exit(main())
