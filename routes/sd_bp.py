"""
Prometheus HTTP service discovery for host monitoring.

GET /api/sd/hosts — Prometheus (in k3s) polls this for its scrape targets: one Grafana
Alloy agent (:12345) per Perimeter-provisioned Linux VM that should be running.

Source of truth is Terraform's linux_vm variables (provision adds a VM, destroy removes
it), so a VM that is down still appears and alerts. Excluded: the k3s nodes (inventory
group k8s_linux; they already run node-exporter) and the vThunder/VyOS appliances, which
can't run Alloy. Bearer-token auth; read-only, no external calls.
"""

import hmac

from flask import Blueprint, jsonify, request

from config import cfg
from helpers.node_updates import K3S_GROUP
from utils.inventory_yaml import find_host_group, group_hosts
from utils.tfvars_io import read_tfvars
from .shared import api_error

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
    return entries


@sd_bp.route("/api/sd/hosts")
def api_sd_hosts():
    if not cfg.SD_TOKEN:
        return api_error("service discovery token not configured", 503)
    if not _authorized(request):
        return api_error("unauthorized", 401)
    return jsonify(sd_targets())
