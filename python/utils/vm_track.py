"""vm_track.json store (VM first/last seen, protection flag) — locked, atomic, fail-closed."""
from __future__ import annotations

import fcntl
import json
from pathlib import Path
from typing import Any, Callable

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
