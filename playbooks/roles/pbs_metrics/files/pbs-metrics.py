#!/usr/bin/env python3
# Managed by Perimeter (Ansible role "pbs_metrics"). Do not edit by hand.
"""PBS backup metrics -> <textfile-dir>/pbs.prom (atomic, 0644). Read-only.

Per backup group (walks <datastore>/{vm,ct,host}/<id>/ and nested ns/<name>/... namespaces):
  pbs_group_last_snapshot_timestamp_seconds / pbs_group_snapshot_count {datastore, ns, type, vmid}
  A snapshot counts only when complete (its dir has index.json.blob); time = the RFC3339 dir name.
From the task list, per worker_type in WORKER_TYPES (running tasks skipped):
  pbs_task_last_success_timestamp_seconds, pbs_task_last_run_timestamp_seconds, pbs_task_failures_24h
pbs_metrics_up is 0 if a command failed; the file is still written.
Usage: pbs-metrics.py <textfile-dir> [group-id-to-ignore ...]
"""
import calendar
import json
import os
import subprocess
import sys
import tempfile
import time

WORKER_TYPES = ("backup", "prune", "garbage_collection", "prunejob", "verificationjob")
GROUP_TYPES = ("vm", "ct", "host")
MANAGER = "proxmox-backup-manager"


def manager_json(*args):
    out = subprocess.run([MANAGER, *args, "--output-format", "json"], capture_output=True, text=True,
                         timeout=120, check=True).stdout
    return json.loads(out)


def snap_time(name):
    try:
        return calendar.timegm(time.strptime(name, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def walk_groups(base, ns=""):
    """Yield (ns, type, id, [complete snapshot times]) under one namespace dir, then its children."""
    for gtype in GROUP_TYPES:
        tdir = os.path.join(base, gtype)
        if not os.path.isdir(tdir):
            continue
        for gid in sorted(os.listdir(tdir)):
            gdir = os.path.join(tdir, gid)
            if not os.path.isdir(gdir):
                continue
            times = [t for s in os.listdir(gdir)
                     if (t := snap_time(s)) is not None and os.path.exists(os.path.join(gdir, s, "index.json.blob"))]
            yield ns, gtype, gid, times
    nsdir = os.path.join(base, "ns")
    if os.path.isdir(nsdir):
        for child in sorted(os.listdir(nsdir)):
            if os.path.isdir(os.path.join(nsdir, child)):
                yield from walk_groups(os.path.join(nsdir, child), f"{ns}/{child}" if ns else child)


def task_stats(tasks, now):
    stats = {w: {"success": None, "run": None, "failures": 0} for w in WORKER_TYPES}
    for t in tasks:
        w, end = t.get("worker_type"), t.get("endtime")
        if w not in stats or not end:      # other types ignored; running tasks have no endtime
            continue
        s = stats[w]
        s["run"] = max(s["run"] or 0, end)
        if t.get("status") == "OK":
            s["success"] = max(s["success"] or 0, end)
        elif end >= now - 86400:
            s["failures"] += 1
    return stats


def esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(groups, stats, up, now):
    L = []
    def head(name, help_):
        L.extend([f"# HELP {name} {help_}", f"# TYPE {name} gauge"])
    head("pbs_group_last_snapshot_timestamp_seconds", "Time of the newest complete snapshot in the backup group.")
    for ds, ns, gtype, gid, times in groups:
        if times:
            L.append(f'pbs_group_last_snapshot_timestamp_seconds{{datastore="{esc(ds)}",ns="{esc(ns)}",type="{gtype}",vmid="{esc(gid)}"}} {max(times)}')
    head("pbs_group_snapshot_count", "Complete snapshots in the backup group.")
    for ds, ns, gtype, gid, times in groups:
        L.append(f'pbs_group_snapshot_count{{datastore="{esc(ds)}",ns="{esc(ns)}",type="{gtype}",vmid="{esc(gid)}"}} {len(times)}')
    if stats is not None:
        head("pbs_task_last_success_timestamp_seconds", "End time of the newest successful task of this type.")
        L += [f'pbs_task_last_success_timestamp_seconds{{worker_type="{w}"}} {s["success"]}'
              for w, s in stats.items() if s["success"]]
        head("pbs_task_last_run_timestamp_seconds", "End time of the newest finished task of this type (any status).")
        L += [f'pbs_task_last_run_timestamp_seconds{{worker_type="{w}"}} {s["run"]}' for w, s in stats.items() if s["run"]]
        head("pbs_task_failures_24h", "Tasks of this type that ended with a status other than OK in the last 24h.")
        L += [f'pbs_task_failures_24h{{worker_type="{w}"}} {s["failures"]}' for w, s in stats.items()]
    head("pbs_metrics_up", "1 if every command and walk succeeded.")
    L.append(f"pbs_metrics_up {1 if up else 0}")
    head("pbs_metrics_last_run_timestamp_seconds", "Time of the last collector run.")
    L.append(f"pbs_metrics_last_run_timestamp_seconds {int(now)}")
    return "\n".join(L) + "\n"


def collect(now, ignore=()):
    up, groups, stats = True, [], None
    try:
        for ds in manager_json("datastore", "list"):
            for ns, gtype, gid, times in walk_groups(ds["path"]):
                if gid not in ignore:
                    groups.append((ds["name"], ns, gtype, gid, times))
    except Exception as e:  # noqa: BLE001  any failure -> pbs_metrics_up 0, keep what we have
        print(f"datastore walk failed: {type(e).__name__}: {e}", file=sys.stderr)
        up = False
    try:
        stats = task_stats(manager_json("task", "list", "--all", "--limit", "1000"), now)
    except Exception as e:  # noqa: BLE001
        print(f"task list failed: {type(e).__name__}: {e}", file=sys.stderr)
        up = False
    return groups, stats, up


def main(out_dir, ignore=()):
    now = time.time()
    groups, stats, up = collect(now, set(ignore))
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".pbs.prom.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(render(groups, stats, up, now))
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(out_dir, "pbs.prom"))
    except BaseException:
        os.unlink(tmp)
        raise
    return 0 if up else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
