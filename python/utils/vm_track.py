"""VM tracking helpers — shared between workflow scripts and Flask routes."""
from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path
from typing import Any, Callable, Optional

from utils.tfvars_io import _atomic_write

VM_TRACK_FILE = Path(__file__).resolve().parent.parent.parent / "vm_track.json"


def _load(path=None) -> dict:
    """Missing file = {}. A corrupt file raises: returning {} would drop every
    protection flag and let the next save write that over the real data."""
    path = Path(path or VM_TRACK_FILE)
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _save(data: dict, path=None) -> None:
    _atomic_write(Path(path or VM_TRACK_FILE), data)


def update(fn: Callable[[dict], Any], path=None) -> Any:
    """Read-modify-write under an exclusive file lock (Flask and worker processes
    both write this file). `fn` mutates the dict in place; its return is passed back."""
    path = Path(path or VM_TRACK_FILE)
    with open(f"{path}.lock", "w") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        data = _load(path)
        result = fn(data)
        _save(data, path)
        return result


def mark_needs_cleanup(
    vmid: int,
    reason: str,
    *,
    hostname: Optional[str] = None,
    ip: Optional[str] = None,
    vm_type: Optional[str] = None,
) -> None:
    """Flag a VM as needing cleanup after a partial provisioning failure.

    The UI surfaces these VMs with a warning badge and a 'Clean Up' button
    that triggers the full destroy chain (terraform destroy + DNS/Netbox/
    tfvars/inventory/SSH key removal).
    """
    def _mark(track):
        entry = track.setdefault(str(vmid), {"first_seen": int(time.time())})
        entry["last_seen"] = int(time.time())
        entry["status"] = "needs_cleanup"
        entry["cleanup_reason"] = reason
        if hostname:
            entry["hostname"] = hostname
        if ip:
            entry["ip"] = ip
        if vm_type:
            entry["vm_type"] = vm_type
    update(_mark)


def clear_cleanup_status(vmid: int) -> None:
    """Remove the needs_cleanup flag after successful cleanup or manual resolution."""
    def _clear(track):
        for key in ("status", "cleanup_reason", "hostname", "ip", "vm_type"):
            track.get(str(vmid), {}).pop(key, None)
    update(_clear)


def remove_vm_tracking(vmid: int) -> None:
    """Remove a VM entry from tracking entirely (after full cleanup)."""
    update(lambda track: track.pop(str(vmid), None))
