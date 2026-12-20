"""
Coverage metrics on Perimeter's /metrics, built from STATE_DIR/coverage.yml (the decisions)
and one Proxmox /cluster/resources read (the state):

  perimeter_host_info{vm, vmid, kind, state, bucket, method, reason} 1   one per host
  perimeter_inventory_hosts{bucket, state}                              counts (full grid, zeros included)
  perimeter_inventory_last_refresh_timestamp_seconds                    last successful Proxmox read

Refreshed at most every REFRESH_SECONDS, inside the scrape. A failed Proxmox read or a bad
coverage.yml keeps the last good data (and the old timestamp, so staleness is alertable).
Guests missing from coverage.yml: Perimeter-made Linux VMs count as monitored/alloy (they're in
/api/sd/hosts); anything else is unknown/none.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from prometheus_client.core import REGISTRY, GaugeMetricFamily

from axapi.utils import qlog_error
from config import cfg

COMPONENT = "COVERAGE"
REFRESH_SECONDS = 60
LABELS = ("vm", "vmid", "kind", "state", "bucket", "method", "reason")
BUCKETS = ("monitored", "adopt", "unknown", "excluded")
STATES = ("running", "stopped", "template", "unknown")

_lock = threading.Lock()
_cache = {"checked": 0.0, "refreshed": 0.0, "hosts": []}


def _short(name: str) -> str:
    """Proxmox name -> vm label: drop a DNS suffix (vth-den.home.x -> vth-den) but keep
    IP-ish or dotted names whole (CGN-vTh-1---55.97, Valheim-OLD--55.x)."""
    m = re.match(r"^([^.]+)\.[a-z][a-z0-9-]*\.[a-z]", name.lower())
    return m.group(1) if m else name.lower()


def _ping(address: str) -> bool:
    try:
        return subprocess.run(["ping", "-c1", "-W1", "-q", address], capture_output=True,
                              timeout=3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def build_hosts(cov: dict, resources: dict, tf_vmids: set, reachable: dict) -> list[dict]:
    """Label sets for perimeter_host_info. `resources` is cluster_vm_health(detail=True)."""
    hosts = []
    for vmid in sorted(set(resources) | set(cov["guests"])):
        if vmid in cov["ignore"]:
            continue
        r = resources.get(vmid) or {}
        g = cov["guests"].get(vmid) or ({"bucket": "monitored", "method": "alloy"} if vmid in tf_vmids
                                        else {"bucket": "unknown", "method": "none"})
        if r.get("template"):
            state = "template"
        else:
            state = r.get("status") if r.get("status") in ("running", "stopped") else "unknown"
        reason = str(g.get("reason", "")) if g["bucket"] == "excluded" else ""
        kind = g.get("kind") or ("template" if state == "template" else "lxc" if r.get("type") == "lxc"
                                 else "appliance" if reason.startswith("appliance") else "vm")
        hosts.append({"vm": g.get("vm") or _short(r.get("name") or str(vmid)), "vmid": str(vmid),
                      "kind": kind, "state": state, "bucket": g["bucket"], "method": g.get("method", "none"),
                      "reason": reason})
    for h in cov["static"]:
        hosts.append({"vm": h["name"], "vmid": "", "kind": h.get("kind", ""),
                      "state": "running" if reachable.get(h["address"]) else "unknown",
                      "bucket": h.get("bucket", "unknown"), "method": h["method"], "reason": ""})
    return [{k: str(v).lower() for k, v in h.items()} for h in hosts]


def perimeter_vmids() -> set:
    """VMIDs Perimeter's Terraform made (monitored/alloy unless coverage.yml says otherwise)."""
    from utils.tfvars_io import read_tfvars
    return {int(v["vm_id"]) for v in read_tfvars(cfg.TF_LINUX_TFVARS_PATH).get("vm_configs", {}).values()
            if str(v.get("vm_id", "")).isdigit()}


def refresh(now: float | None = None) -> None:
    now = now or time.time()
    with _lock:
        if now - _cache["checked"] < REFRESH_SECONDS:
            return
        _cache["checked"] = now
        from routes.sd_bp import load_coverage
        from routes.shared import cluster_vm_health
        try:
            cov = load_coverage()
        except (ValueError, TypeError, AttributeError, OSError) as e:
            qlog_error(COMPONENT, f"coverage.yml invalid, keeping last good metrics: {e}")
            return
        resources = cluster_vm_health(detail=True)
        if not resources:
            return  # Proxmox unreachable: keep last good data and timestamp
        tf_vmids = perimeter_vmids()
        addresses = [h["address"] for h in cov["static"]]
        with ThreadPoolExecutor(max_workers=max(1, len(addresses))) as pool:
            reachable = dict(zip(addresses, pool.map(_ping, addresses)))
        _cache["hosts"] = build_hosts(cov, resources, tf_vmids, reachable)
        _cache["refreshed"] = now


class CoverageCollector:
    def describe(self):
        """Names only, so registering doesn't trigger a Proxmox read at import."""
        yield GaugeMetricFamily("perimeter_host_info", "", labels=LABELS)
        yield GaugeMetricFamily("perimeter_inventory_hosts", "", labels=("bucket", "state"))
        yield GaugeMetricFamily("perimeter_inventory_last_refresh_timestamp_seconds", "")

    def collect(self):
        refresh()
        hosts, refreshed = _cache["hosts"], _cache["refreshed"]
        info = GaugeMetricFamily("perimeter_host_info", "One series per inventory host (coverage decision + state)",
                                 labels=LABELS)
        for h in hosts:
            info.add_metric([h[k] for k in LABELS], 1)
        yield info
        counts = GaugeMetricFamily("perimeter_inventory_hosts", "Inventory hosts by bucket and state",
                                   labels=("bucket", "state"))
        for b in BUCKETS:
            for s in STATES:
                counts.add_metric([b, s], sum(1 for h in hosts if h["bucket"] == b and h["state"] == s))
        yield counts
        yield GaugeMetricFamily("perimeter_inventory_last_refresh_timestamp_seconds",
                                "Unix time of the last successful Proxmox read (0 = never)", value=refreshed)


REGISTRY.register(CoverageCollector())  # module imports once per process; only the Flask /metrics imports it
