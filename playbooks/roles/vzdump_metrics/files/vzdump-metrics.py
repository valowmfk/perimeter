#!/usr/bin/env python3
# Managed by Perimeter (Ansible role "vzdump_metrics"). Do not edit by hand.
"""Newest complete vzdump archive per guest on one storage -> <textfile-dir>/vzdump.prom. Read-only.

  vzdump_last_backup_timestamp_seconds{storage, vmid, type}   type: qemu | lxc
  vzdump_metrics_up 1|0 (0 if the storage path or listing failed; the file is still written)
Only finished archives count: .log/.notes and in-progress .dat/.tmp files never match. The timestamp in
the file name is the node's local time, so it's parsed in this host's timezone.
Usage: vzdump-metrics.py <storage> <textfile-dir> [vmid-to-ignore ...]
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

ARCHIVE = re.compile(r"^vzdump-(qemu|lxc)-(\d+)-(\d{4}_\d{2}_\d{2}-\d{2}_\d{2}_\d{2})\.(?:vma|tar)(?:\.(?:zst|gz|lzo))?$")


def storage_path(storage):
    out = subprocess.run(["pvesh", "get", f"/storage/{storage}", "--output-format", "json"],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    return json.loads(out)["path"]


def newest(names, ignore=()):
    """{(type, vmid): unix time} of the newest finished archive per guest."""
    best = {}
    for n in names:
        m = ARCHIVE.match(n)
        if not m or m.group(2) in ignore:
            continue
        ts = time.mktime(time.strptime(m.group(3), "%Y_%m_%d-%H_%M_%S"))  # local time, as vzdump writes it
        key = (m.group(1), m.group(2))
        best[key] = max(best.get(key, 0), ts)
    return best


def esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def main(storage, out_dir, ignore=()):
    now, up, best = time.time(), True, {}
    try:
        best = newest(os.listdir(os.path.join(storage_path(storage), "dump")), set(ignore))
    except Exception as e:  # noqa: BLE001  any failure -> vzdump_metrics_up 0, file still written
        print(f"listing failed: {type(e).__name__}: {e}", file=sys.stderr)
        up = False
    L = ["# HELP vzdump_last_backup_timestamp_seconds Time of the newest finished vzdump archive for the guest.",
         "# TYPE vzdump_last_backup_timestamp_seconds gauge"]
    L += [f'vzdump_last_backup_timestamp_seconds{{storage="{esc(storage)}",vmid="{vmid}",type="{t}"}} {int(ts)}'
          for (t, vmid), ts in sorted(best.items(), key=lambda kv: (kv[0][0], int(kv[0][1])))]
    L += ["# HELP vzdump_metrics_up 1 if the storage was resolved and listed.", "# TYPE vzdump_metrics_up gauge",
          f"vzdump_metrics_up {1 if up else 0}",
          "# HELP vzdump_metrics_last_run_timestamp_seconds Time of the last collector run.",
          "# TYPE vzdump_metrics_last_run_timestamp_seconds gauge", f"vzdump_metrics_last_run_timestamp_seconds {int(now)}"]
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".vzdump.prom.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(L) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(out_dir, "vzdump.prom"))
    except BaseException:
        os.unlink(tmp)
        raise
    return 0 if up else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
