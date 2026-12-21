"""
Prometheus HTTP service discovery for host monitoring.

GET /api/sd/hosts — Prometheus (in k3s) polls this for its scrape targets: one Grafana
Alloy agent (:12345) per Perimeter-provisioned Linux VM that should be running.

Source of truth is Terraform's linux_vm variables (provision adds a VM, destroy removes
it), so a VM that is down still appears and alerts, plus hosts adopted into monitoring
(coverage.yml bucket=monitored, method=alloy) that Perimeter didn't create. Excluded: the k3s nodes (inventory
group k8s_linux; they already run node-exporter) and the vThunder/VyOS appliances, which
can't run Alloy. Bearer-token auth; read-only, no external calls.

GET /api/sd/probes — blackbox targets (same token). Built from STATE_DIR/coverage.yml, the
single source of truth for coverage decisions, plus live guest state from Proxmox: ICMP for
running guests whose bucket is monitored or adopt, plus every static host; DNS for the
hosts listed under dns. Excluded/unknown guests and stopped guests get no probes. URLs under
http: (OBS-16 Checks page) become probe="http" groups, labels vm=<name>, kind=service, severity.
"""

import hmac

from flask import Blueprint, jsonify, request

from config import cfg
from helpers.node_updates import K3S_GROUP
from utils.inventory_yaml import find_host_by_name, find_host_group, group_hosts
from utils.tfvars_io import read_tfvars
from .shared import api_error, cluster_vm_health

sd_bp = Blueprint("sd", __name__)

ALLOY_PORT = 12345
_BEARER = "Bearer "


def _authorized(req) -> bool:
    """Constant-time Bearer-token check (bytes, so a non-ASCII header can't raise)."""
    header = req.headers.get("Authorization", "")
    if not header.startswith(_BEARER):
        return False
    return hmac.compare_digest(header[len(_BEARER):].encode(), cfg.SD_TOKEN.encode())


def sd_targets() -> list:
    """http_sd entries for every monitored VM ([] when there are none)."""
    vms = read_tfvars(cfg.TF_LINUX_TFVARS_PATH).get("vm_configs", {})
    try:
        excluded = group_hosts(K3S_GROUP)
    except FileNotFoundError:
        excluded = set()
    entries = []
    for fqdn, vm in sorted(vms.items()):
        if fqdn in excluded:
            continue
        labels = {
            "vm": fqdn.split(".")[0],
            "os": vm.get("os_type", ""),
            "managed_by": "perimeter",
            "proxmox_node": vm.get("node", ""),
            "vmid": str(vm.get("vm_id", "")),
            "inventory_group": find_host_group(fqdn) or "",
        }
        entries.append({
            "targets": [f"{fqdn}:{ALLOY_PORT}"],
            "labels": {k: str(v) for k, v in labels.items() if v not in ("", None)},
        })
    # Adopted hosts (not made by Perimeter): listed once coverage.yml marks them monitored,
    # i.e. after Alloy is installed, so a host waiting for adoption never shows as down.
    cov = load_coverage()
    listed = {e["labels"]["vm"] for e in entries}
    for vmid, g in sorted(cov["guests"].items()):
        if vmid in cov["ignore"] or g["bucket"] != "monitored" or g["method"] != "alloy" or g["vm"] in listed:
            continue
        # FQDN, group and os come from the inventory (adoption runs Ansible from it anyway);
        # not in the inventory -> scrape by address.
        fqdn, group, hostvars = find_host_by_name(g["vm"]) or (g["address"], "", {})
        labels = {"vm": g["vm"], "os": hostvars.get("os_type", ""), "managed_by": "adopted",
                  # shortcut: single-node Proxmox, so the node is PM_NODE; read it from Proxmox if a 2nd node appears
                  "proxmox_node": cfg.PM_NODE, "vmid": str(vmid), "inventory_group": group}
        entries.append({
            "targets": [f"{fqdn}:{ALLOY_PORT}"],
            "labels": {k: str(v) for k, v in labels.items() if v not in ("", None)},
        })
    # Static hosts (outside Proxmox) with Alloy: same entry, minus vmid/proxmox_node.
    for h in cov["static"]:
        if h.get("bucket") != "monitored" or h["method"] != "alloy" or h["name"] in listed:
            continue
        fqdn, group, hostvars = find_host_by_name(h["name"]) or (h["address"], "", {})
        labels = {"vm": h["name"], "os": hostvars.get("os_type", ""), "managed_by": "adopted",
                  "inventory_group": group}
        entries.append({
            "targets": [f"{fqdn}:{ALLOY_PORT}"],
            "labels": {k: str(v) for k, v in labels.items() if v not in ("", None)},
        })
    return entries


BUCKETS = {"monitored", "adopt", "excluded", "unknown"}
METHODS = {"alloy", "node-exporter", "snmp", "probe", "none"}
PROBED = {"monitored", "adopt"}
SEVERITIES = {"warning", "critical"}


def load_coverage(path=None) -> dict:
    """Parse + validate coverage.yml; raises ValueError on a bad decision so a typo can't
    silently drop probes. Missing file = no decisions yet."""
    from ruamel.yaml import YAML
    try:
        with open(path or cfg.COVERAGE_FILE) as f:
            doc = YAML(typ="safe").load(f) or {}
    except FileNotFoundError:
        return {"guests": {}, "static": [], "dns": [], "http": [], "ignore": set()}
    guests = {int(k): dict(v) for k, v in (doc.get("guests") or {}).items()}
    for vmid, g in guests.items():
        if g.get("bucket") not in BUCKETS or g.get("method", "none") not in METHODS:
            raise ValueError(f"coverage.yml guest {vmid}: bad bucket/method {g}")
        if g["bucket"] in PROBED and not (g.get("vm") and g.get("address")):
            raise ValueError(f"coverage.yml guest {vmid}: {g['bucket']} needs vm and address")
    static = [dict(h) for h in doc.get("static") or []]
    for h in static:
        if not (h.get("name") and h.get("address")) or h.get("method") not in METHODS:
            raise ValueError(f"coverage.yml static host: needs name, address and a valid method: {h}")
        if h.get("severity", "warning") not in SEVERITIES:
            raise ValueError(f"coverage.yml static host {h['name']}: severity must be warning or critical")
    from helpers.checks import url_problem  # lazy: helpers.checks imports this module
    names = {g["vm"] for g in guests.values() if g.get("vm")} | {h["name"] for h in static}
    dns = list(doc.get("dns") or [])
    if not set(dns) <= names:
        raise ValueError(f"coverage.yml dns: unknown hosts {sorted(set(dns) - names)}")
    http = [dict(c) for c in doc.get("http") or []]
    for c in http:
        bad = url_problem(str(c.get("url", "")))
        if c.get("severity") not in SEVERITIES:
            bad = "severity must be warning or critical"
        if not c.get("name") or c["name"] in names:
            bad = "needs a name that no host or other check uses"
        if bad:
            raise ValueError(f"coverage.yml http check {c.get('name')}: {bad}")
        names.add(c["name"])
    return {"guests": guests, "static": static, "dns": dns, "http": http,
            "ignore": {int(i) for i in doc.get("ignore") or []}}


def probe_targets(cov: dict, health: dict) -> list:
    """http_sd entries; `health` is {vmid: {"status": ...}} from Proxmox."""
    hosts = []  # (name, address, labels)
    for vmid, g in sorted(cov["guests"].items()):
        state = (health.get(vmid) or {}).get("status")
        if vmid in cov["ignore"] or g["bucket"] not in PROBED or state != "running":
            continue
        labels = {"kind": g.get("kind", "vm"), "method": g["method"], "bucket": g["bucket"], "vmid": str(vmid)}
        if (health.get(vmid) or {}).get("node"):  # lets Alertmanager hide guest alerts while their node is down
            labels["proxmox_node"] = health[vmid]["node"]
        hosts.append((g["vm"], g["address"], labels))
    for h in cov["static"]:
        labels = {"kind": h.get("kind", ""), "method": h["method"], "bucket": h.get("bucket", "unknown")}
        if h.get("severity"):
            labels["severity"] = h["severity"]
        hosts.append((h["name"], h["address"], labels))
    entries = []
    for name, addr, labels in hosts:
        for probe in ["icmp"] + (["dns"] if name in cov["dns"] else []):
            entries.append({"targets": [addr], "labels": {"vm": name, **labels, "probe": probe}})
    for c in cov.get("http", []):
        entries.append({"targets": [c["url"]], "labels": {"vm": c["name"], "kind": "service",
                                                           "severity": c["severity"], "probe": "http"}})
    return entries


@sd_bp.route("/api/sd/probes")
def api_sd_probes():
    if not cfg.SD_TOKEN:
        return api_error("service discovery token not configured", 503)
    if not _authorized(request):
        return api_error("unauthorized", 401)
    try:
        cov = load_coverage()
    except (ValueError, TypeError, AttributeError, OSError) as e:
        return api_error(f"coverage.yml invalid: {e}", 500)
    health = cluster_vm_health(detail=True)
    if not health:  # 503 makes Prometheus keep its last good target list
        return api_error("Proxmox unreachable; guest state unknown", 503)
    return jsonify(probe_targets(cov, health))


@sd_bp.route("/api/sd/hosts")
def api_sd_hosts():
    if not cfg.SD_TOKEN:
        return api_error("service discovery token not configured", 503)
    if not _authorized(request):
        return api_error("unauthorized", 401)
    try:
        return jsonify(sd_targets())
    except (ValueError, TypeError, AttributeError, OSError) as e:  # bad coverage.yml: keep Prometheus on its last good list
        return api_error(f"coverage.yml invalid: {e}", 500)
