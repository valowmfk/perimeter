#!/usr/bin/env python3
# Managed by Perimeter (Ansible role "pve_guest_stops"). Do not edit by hand.
"""Was each stopped guest's last stop clean? -> <textfile-dir>/guest_stops.prom. Read-only (OBS-13).

  perimeter_guest_stop_unexpected{vmid, type, guest}   one series per stopped, non-template guest on this node
    qemu: from the newest qmeventd -v line in the last 2h, "<vmid>: executing cleanup (graceful: N, guest: N)":
          graceful 1 -> 0 (any clean exit: PVE stop/shutdown task or in-guest poweroff), graceful 0 -> 1
          (QEMU died without a QMP SHUTDOWN: crash, kill, host OOM). No such line in 2h -> no series.
    lxc:  1 if the kernel OOM-killed in the container's memcg in the last 2h, else 0.
  perimeter_guest_stop_metrics_up 1|0   0 if the guest list or a journal read failed; then no guest series,
    never a default 0 (the rule suppresses only on a 0).
`guest` is the Proxmox name: `vm` would clash with the scrape target's own vm label (the node).
Usage: pve-guest-stops.py <textfile-dir> [vmid-to-ignore ...]
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

WINDOW = "-2h"  # only judge the stop being alerted on, never an older one
CLEANUP = re.compile(r"^(\d+): executing cleanup \(graceful: (\d)")
LXC_OOM = re.compile(r"memcg=/lxc/(\d+)\b")


def _run(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=True).stdout


def stopped_guests(node, ignore=()):
    """[(type, vmid, name)] for stopped non-template guests on this node."""
    out = []
    for kind in ("qemu", "lxc"):
        for g in json.loads(_run("pvesh", "get", f"/nodes/{node}/{kind}", "--output-format", "json")):
            vmid = str(g["vmid"])
            if g.get("status") == "stopped" and not g.get("template") and vmid not in ignore:
                out.append((kind, vmid, g.get("name", "")))
    return out


def judge(guests, qmeventd_lines, kernel_lines):
    """{(type, vmid, name): 0|1}; qemu guests with no cleanup line in the window are left out."""
    graceful = {}
    for line in qmeventd_lines:  # oldest first: the newest line per vmid wins
        m = CLEANUP.match(line)
        if m:
            graceful[m.group(1)] = m.group(2) == "1"
    oom = {m.group(1) for line in kernel_lines for m in LXC_OOM.finditer(line)}
    res = {}
    for kind, vmid, name in guests:
        if kind == "lxc":
            res[(kind, vmid, name)] = 1 if vmid in oom else 0
        elif vmid in graceful:
            res[(kind, vmid, name)] = 0 if graceful[vmid] else 1
    return res


def esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def main(out_dir, ignore=()):
    now, up, res = time.time(), True, {}
    try:
        guests = stopped_guests(os.uname().nodename.split(".")[0], set(ignore))
        qm = _run("journalctl", "-t", "qmeventd", "--since", WINDOW, "-o", "cat", "--no-pager").splitlines()
        kern = _run("journalctl", "-k", "--since", WINDOW, "-o", "cat", "--no-pager").splitlines()
        res = judge(guests, qm, kern)
    except Exception as e:  # noqa: BLE001  any failure -> up 0 and no guest series
        print(f"collect failed: {type(e).__name__}: {e}", file=sys.stderr)
        up, res = False, {}
    L = ["# HELP perimeter_guest_stop_unexpected 1 if the stopped guest's last stop (last 2h) was not clean.",
         "# TYPE perimeter_guest_stop_unexpected gauge"]
    L += [f'perimeter_guest_stop_unexpected{{vmid="{vmid}",type="{kind}",guest="{esc(name)}"}} {v}'
          for (kind, vmid, name), v in sorted(res.items(), key=lambda kv: int(kv[0][1]))]
    L += ["# HELP perimeter_guest_stop_metrics_up 1 if the guest list and journals were read.",
          "# TYPE perimeter_guest_stop_metrics_up gauge", f"perimeter_guest_stop_metrics_up {1 if up else 0}",
          "# HELP perimeter_guest_stop_metrics_last_run_timestamp_seconds Time of the last collector run.",
          "# TYPE perimeter_guest_stop_metrics_last_run_timestamp_seconds gauge",
          f"perimeter_guest_stop_metrics_last_run_timestamp_seconds {int(now)}"]
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".guest_stops.prom.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(L) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(out_dir, "guest_stops.prom"))
    except BaseException:
        os.unlink(tmp)
        raise
    return 0 if up else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
