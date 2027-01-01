"""Shared state, helpers, and imports used across all blueprints."""

import ipaddress
import os
import re
import time
import yaml
import requests
from flask import abort, jsonify, request

from config import cfg
from utils import vm_track

# ── Shared mutable state ────────────────────────────────────
cert_sessions = {}
_netbox_cache = {"data": None, "ts": 0}

# TTL for completed jobs and cert sessions (seconds)
COMPLETED_TTL = 3600  # 1 hour

# Maximum runtime for subprocess operations (seconds)
SUBPROCESS_TIMEOUT = 3600  # 1 hour — covers Terraform + Ansible runs


def api_error(message: str, status: int = 400):
    """Return a consistent JSON error response. Single place to change the format."""
    return jsonify({"success": False, "error": message}), status

# ── Config aliases (read-only, for convenience) ─────────────
ROOT_DIR = str(cfg.ROOT_DIR)
SCRIPTS_DIR = str(cfg.SCRIPTS_DIR)
LINUX_SCRIPT_DIR = str(cfg.LINUX_SCRIPT_DIR)
VTHUNDER_SCRIPT_DIR = str(cfg.VTHUNDER_SCRIPT_DIR)
HELPERS_SCRIPT_DIR = str(cfg.HELPERS_SCRIPT_DIR)
PLAYBOOK_DIR = str(cfg.PLAYBOOK_DIR)
GENERATED_PLAYBOOK_DIR = str(cfg.GENERATED_PLAYBOOK_DIR)
PLAYBOOK_TEMPLATE_DIR = str(cfg.PLAYBOOK_TEMPLATE_DIR)
INVENTORY_DIR = str(cfg.INVENTORY_DIR)
TERRAFORM_DIR = str(cfg.TERRAFORM_DIR)
CERTIFICATE_DIR = str(cfg.CERTIFICATE_DIR)
TF_LINUX_STATE_PATH = str(cfg.TF_LINUX_STATE_PATH)
TF_VTHUNDER_STATE_PATH = str(cfg.TF_VTHUNDER_STATE_PATH)
TF_VYOS_STATE_PATH = str(cfg.TF_VYOS_STATE_PATH)
TF_LINUX_TFVARS_PATH = str(cfg.TF_LINUX_TFVARS_PATH)
TF_VTHUNDER_TFVARS_PATH = str(cfg.TF_VTHUNDER_TFVARS_PATH)
TF_VYOS_TFVARS_PATH = str(cfg.TF_VYOS_TFVARS_PATH)
VM_TRACK_FILE = str(cfg.VM_TRACK_FILE)
CERT_DOMAINS = cfg.cert_domains
ALLOWED_CERT_FILES = cfg.ALLOWED_CERT_FILES

PM_API_URL = cfg.PM_API_URL
PM_API_TOKEN_ID = cfg.PM_API_TOKEN_ID
PM_API_TOKEN_SECRET = cfg.PM_API_TOKEN_SECRET
NETBOX_URL = cfg.NETBOX_URL
NETBOX_API_TOKEN = cfg.NETBOX_API_TOKEN
NETBOX_CACHE_TTL = cfg.NETBOX_CACHE_TTL

pm_headers = cfg.pm_headers
netbox_headers = cfg.netbox_headers


# ── Input validation ───────────────────────────────────────

import ipaddress

# RFC 1123 label: lowercase alphanumeric, hyphens allowed (not leading/trailing), max 63 chars
_LABEL_RE = re.compile(r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$')


def _valid_hostname(hostname: str) -> bool:
    """Validate hostname — accepts short names (snmp) or FQDNs (snmp.home.klouda.co)."""
    if not hostname or len(hostname) > 253:
        return False
    labels = hostname.split('.')
    return all(_LABEL_RE.match(label) for label in labels)


def validate_vm_params(data: dict):
    """Validate VM creation parameters. Returns error message or None if valid."""
    hostname = data.get("hostname", "")
    ip = data.get("ip", "")
    vm_id = data.get("vm_id")
    cpu = data.get("cpu")
    ram = data.get("ram")
    disk = data.get("disk")

    if not _valid_hostname(str(hostname)):
        return "Invalid hostname. Use lowercase alphanumeric with optional hyphens/dots (e.g. snmp or snmp.home.klouda.co)."

    if not ip:
        return "IP address is required."
    try:
        addr = ipaddress.IPv4Address(ip)
        from config import subnet_for_ip
        if subnet_for_ip(ip) is None:
            allowed = ", ".join(cfg.SUBNETS.keys())
            return f"IP {ip} is outside configured subnets ({allowed})."
    except (ipaddress.AddressValueError, ValueError):
        return f"Invalid IPv4 address: {ip}"

    if vm_id is not None:
        try:
            vid = int(vm_id)
        except (ValueError, TypeError):
            return "vm_id must be an integer."
        if not 100 <= vid <= 9999:
            return f"VMID {vid} out of range (100-9999)."

    if cpu is not None:
        try:
            cpu_val = int(cpu)
        except (ValueError, TypeError):
            return "cpu must be an integer."
        if not 1 <= cpu_val <= 128:
            return f"CPU count {cpu_val} out of range (1-128)."

    if ram is not None:
        try:
            ram_val = int(ram)
        except (ValueError, TypeError):
            return "ram must be an integer (MB)."
        if not 512 <= ram_val <= 262144:
            return f"RAM {ram_val} MB out of range (512-262144)."

    if disk is not None:
        try:
            disk_val = int(disk)
        except (ValueError, TypeError):
            return "disk must be an integer (GB)."
        if not 10 <= disk_val <= 5000:
            return f"Disk {disk_val} GB out of range (10-5000)."

    return None


# ── Security helpers ────────────────────────────────────────

def install_source_allowlist(app, allowed):
    """Refuse (403) any request whose TCP source is not loopback or in `allowed`.
    Uses request.remote_addr only: X-Forwarded-For is client-controlled.
    shortcut: the port stays open and the dev server still parses every request; add a firewall rule when ready."""
    if not allowed:
        return

    @app.before_request
    def _check_source():
        try:
            ip = ipaddress.ip_address(request.remote_addr or "")
        except ValueError:
            abort(403)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_loopback and not any(ip in net for net in allowed):
            app.logger.warning("blocked direct request from %s to %s", ip, request.path)
            abort(403)


def is_safe_filename(filename):
    """Validate filename to prevent path traversal attacks."""
    if not filename:
        return False
    dangerous_patterns = ['..', '/', '\\', '\0']
    for pattern in dangerous_patterns:
        if pattern in filename:
            return False
    if not re.match(r'^[a-zA-Z0-9._-]+$', filename):
        return False
    return True


# ── VM tracking ─────────────────────────────────────────────

def load_vm_track():
    """Raises on a corrupt file (fail closed: protection flags must not vanish)."""
    return vm_track._load(VM_TRACK_FILE)


def update_vm_track(fn):
    """Locked read-modify-write of vm_track.json; see utils.vm_track.update."""
    return vm_track.update(fn, VM_TRACK_FILE)


# ── Playbook / Inventory helpers ────────────────────────────

def list_playbooks():
    """Code playbooks plus generated/operator-added ones (same dir in the default layout)."""
    names = set()
    for d in (PLAYBOOK_DIR, GENERATED_PLAYBOOK_DIR):
        if os.path.isdir(d):
            names.update(f for f in os.listdir(d) if f.endswith((".yml", ".yaml")))
    return sorted(names)


def resolve_playbook(name):
    """Path of playbook `name` (already is_safe_filename-checked), code dir first, or None."""
    for d in (PLAYBOOK_DIR, GENERATED_PLAYBOOK_DIR):
        path = os.path.join(d, name)
        if os.path.realpath(path).startswith(os.path.realpath(d) + os.sep) and os.path.isfile(path):
            return path
    return None


def list_inventories():
    if not os.path.isdir(INVENTORY_DIR):
        return []
    return sorted(
        f for f in os.listdir(INVENTORY_DIR)
        if f.endswith((".yml", ".yaml", ".ini"))
    )


def load_inventory_yaml(filename):
    """Load inventory YAML file with security validation."""
    if not filename or not is_safe_filename(filename):
        return {}
    path = os.path.join(INVENTORY_DIR, filename)
    real_inventory_dir = os.path.realpath(INVENTORY_DIR)
    real_file_path = os.path.realpath(path)
    if not real_file_path.startswith(real_inventory_dir):
        return {}
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r") as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        data = {}
    return data


# ── vThunder helpers ────────────────────────────────────────

def get_vthunder_host_credentials(inventory_file, group_name, host_address):
    """Extract vThunder credentials for a specific host from inventory."""
    inventory = load_inventory_yaml(inventory_file)
    if group_name not in inventory:
        return None
    group = inventory[group_name]
    hosts = group.get('hosts', {})
    if host_address not in hosts:
        return None
    group_vars = group.get('vars', {})
    username = group_vars.get('ansible_username', 'admin')
    password = os.getenv('VTH_ADMIN_PASS', '')
    if not password:
        password_raw = group_vars.get('ansible_password', '')
        if '{{' in str(password_raw):
            password = os.getenv('ANSIBLE_BECOME_PASS', '')
        else:
            password = password_raw
    port = group_vars.get('ansible_port', 443)
    return {'username': username, 'password': password, 'port': port}


# ── Proxmox helpers ─────────────────────────────────────────

def get_vm_health(node: str, vmid: int):
    """Fetch VM status from Proxmox API."""
    headers = pm_headers()
    if not headers:
        return {"status": "unknown", "qmpstatus": "unknown", "uptime": 0}
    try:
        url = f"{PM_API_URL}/nodes/{node}/qemu/{vmid}/status/current"
        r = requests.get(url, headers=headers, verify=False, timeout=5)
        r.raise_for_status()
        data = r.json().get("data", {})
        return {
            "status": data.get("status", "unknown"),
            "qmpstatus": data.get("qmpstatus", "unknown"),
            "uptime": data.get("uptime", 0),
        }
    except Exception:
        return {"status": "error", "qmpstatus": "unknown", "uptime": 0}


def cluster_vm_health(detail: bool = False) -> dict:
    """{vmid: health} for every VM in one /cluster/resources call ({} if Proxmox is unreachable).
    Same shape as get_vm_health, minus qmpstatus (not in this endpoint; the UI reads only status).
    detail=True adds name, type (qemu|lxc), template (bool) and node."""
    headers = pm_headers()
    if not headers:
        return {}
    try:
        r = requests.get(f"{PM_API_URL}/cluster/resources?type=vm", headers=headers,
                         verify=False, timeout=5)
        r.raise_for_status()
        out = {}
        for item in r.json().get("data", []):
            if "vmid" not in item:
                continue
            h = {"status": item.get("status", "unknown"), "uptime": item.get("uptime", 0)}
            if detail:
                h.update(name=item.get("name", ""), type=item.get("type", ""), template=bool(item.get("template")),
                         node=item.get("node", ""))
            out[int(item["vmid"])] = h
        return out
    except Exception:
        return {}


def list_proxmox_templates():
    """Query Proxmox API to discover templates and ACOS appliances."""
    headers = pm_headers()
    if not headers:
        return []
    url = f"{PM_API_URL}/nodes/{cfg.PM_NODE}/qemu"
    try:
        r = requests.get(url, headers=headers, verify=False, timeout=5)
        data = r.json().get("data") or []
    except Exception:
        return []
    templates = []
    for vm in data:
        name = vm.get("name", "")
        vmid = vm.get("vmid")
        is_template = vm.get("template", 0) == 1
        if is_template:
            templates.append({"name": name, "vmid": vmid})
        elif name.lower().startswith("acos"):
            templates.append({"name": name, "vmid": vmid})
    return sorted(templates, key=lambda t: t["name"])



def resolve_template_id(name: str, template_id) -> tuple:
    """Return (vmid, error) for the template named `name`, looked up live.

    A template refresh gives the template a new VMID (59000 <-> 58000), so a page
    loaded before the refresh sends a VMID that is gone. The name wins; the sent
    VMID is used only when the name doesn't pick exactly one template.
    """
    try:
        template_id = int(template_id)
    except (TypeError, ValueError):
        return None, f"template_id must be a number, got {template_id!r}"
    templates = list_proxmox_templates()
    if not templates:  # Proxmox unreachable: keep the page's VMID, the clone reports the failure
        return template_id, None
    by_name = [t["vmid"] for t in templates if t["name"] == name]
    if len(by_name) == 1:
        return by_name[0], None
    if template_id in {t["vmid"] for t in templates}:
        return template_id, None
    return None, f"Template '{name}' (VMID {template_id}) no longer exists on Proxmox; reload the page and pick it again"

def get_node_bridges(node: str = None):
    """Query Proxmox for vmbr* bridges on a node."""
    node = node or cfg.PM_NODE
    headers = pm_headers()
    if not headers:
        return []
    try:
        url = f"{PM_API_URL}/nodes/{node}/network"
        r = requests.get(url, headers=headers, verify=False, timeout=5)
        r.raise_for_status()
        data = r.json().get("data", [])
    except Exception:
        return []
    bridges = []
    for item in data:
        if item.get("type") == "bridge" and item.get("iface", "").startswith("vmbr"):
            bridges.append(item["iface"])
    return sorted(bridges)
