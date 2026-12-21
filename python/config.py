"""Centralized configuration for Perimeter Automation Platform."""
from __future__ import annotations

import ipaddress
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict

from utils.sops_env import load_env, SopsEnvError


def _fatal(message: str) -> None:
    """Abort startup loudly. stderr lands in the journal; exit(1) trips
    systemd's Restart=on-failure so a transient hiccup self-heals and a
    persistent one shows as a failed unit — never a silent half-boot."""
    sys.stderr.write(f"\n[perimeter] FATAL: {message}\n")
    raise SystemExit(1)


# Load SOPS-encrypted secrets into the process environment so that os.getenv()
# picks them up even without the systemd EnvironmentFile. Fail fast and loud if
# we're set up to use SOPS but decryption fails — better a visible crash than a
# half-configured boot with empty secrets (the 2026-06-12 Proxmox outage). When
# no age key is configured (tests, fresh checkouts, CI) we stay best-effort.
_age_key = os.getenv("SOPS_AGE_KEY_FILE", "")
_sops_expected = bool(_age_key) and Path(_age_key).is_file()

try:
    _sops_env = load_env(required=_sops_expected)
except SopsEnvError as _e:
    _fatal(str(_e))

for _k, _v in _sops_env.items():
    os.environ.setdefault(_k, _v)

# Surface an empty/partial secrets file immediately rather than 503-ing later.
if _sops_expected:
    _missing = [_k for _k in ("PM_API_TOKEN_ID", "PM_API_TOKEN_SECRET") if not os.getenv(_k)]
    if _missing:
        _fatal(f"secrets decrypted but missing required keys: {', '.join(_missing)}")


def _parse_subnets_env() -> dict:
    """Parse PERIMETER_SUBNETS env var — handles JSON or empty/malformed gracefully."""
    raw = os.getenv("PERIMETER_SUBNETS", "")
    if not raw or raw.strip() in ("{}", ""):
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


def _parse_allowed_sources() -> list:
    """Parse PERIMETER_ALLOWED_SOURCES (comma-separated IPs/CIDRs). Empty = allow all.
    A bad entry is fatal: silently dropping it could open or lock out the app."""
    raw = os.getenv("PERIMETER_ALLOWED_SOURCES", "")
    try:
        return [ipaddress.ip_network(s.strip(), strict=False) for s in raw.split(",") if s.strip()]
    except ValueError as e:
        _fatal(f"PERIMETER_ALLOWED_SOURCES: {e}")


@dataclass
class Config:
    """All paths, constants, and environment-driven settings in one place."""

    # ── Core paths ──────────────────────────────────────────────
    ROOT_DIR: Path = field(
        default_factory=lambda: Path(
            os.getenv("PERIMETER_ROOT", os.getenv("QBRANCH_ROOT", "/opt/perimeter"))
        )
    )
    DOCKER_COMPOSE_DIR: Path = field(
        default_factory=lambda: Path(
            os.getenv("DOCKER_COMPOSE_DIR", "/opt/docker")
        )
    )

    # ── Derived paths (set in __post_init__) ────────────────────
    SCRIPTS_DIR: Path = field(init=False)
    LINUX_SCRIPT_DIR: Path = field(init=False)
    VTHUNDER_SCRIPT_DIR: Path = field(init=False)
    HELPERS_SCRIPT_DIR: Path = field(init=False)
    PLAYBOOK_DIR: Path = field(init=False)
    PLAYBOOK_TEMPLATE_DIR: Path = field(init=False)
    INVENTORY_DIR: Path = field(init=False)
    COVERAGE_FILE: Path = field(init=False)
    TERRAFORM_DIR: Path = field(init=False)
    CERTIFICATE_DIR: Path = field(init=False)
    WEB_DIR: Path = field(init=False)

    # Terraform state & tfvars paths
    TF_LINUX_STATE_PATH: Path = field(init=False)
    TF_VTHUNDER_STATE_PATH: Path = field(init=False)
    TF_VYOS_STATE_PATH: Path = field(init=False)
    TF_LINUX_TFVARS_PATH: Path = field(init=False)
    TF_VTHUNDER_TFVARS_PATH: Path = field(init=False)
    TF_VYOS_TFVARS_PATH: Path = field(init=False)

    # VM tracking
    VM_TRACK_FILE: Path = field(init=False)

    # Runtime state (see __post_init__)
    STATE_DIR: Path = field(init=False)
    DB_PATH: Path = field(init=False)
    RUN_LOG_DIR: Path = field(init=False)
    LOG_DIR: Path = field(init=False)
    DATA_DIR: Path = field(init=False)
    TF_WORK_DIR: Path = field(init=False)
    GENERATED_PLAYBOOK_DIR: Path = field(init=False)

    # ── Proxmox ─────────────────────────────────────────────────
    PM_API_URL: str = field(
        default_factory=lambda: os.getenv(
            "PM_API_URL", "https://proxmox:8006/api2/json"
        )
    )
    PM_API_TOKEN_ID: str = field(
        default_factory=lambda: os.getenv("PM_API_TOKEN_ID", "")
    )
    PM_API_TOKEN_SECRET: str = field(
        default_factory=lambda: os.getenv("PM_API_TOKEN_SECRET", "")
    )
    PM_NODE: str = field(
        default_factory=lambda: os.getenv("PM_NODE", "pve")
    )

    # ── Netbox ──────────────────────────────────────────────────
    NETBOX_URL: str = field(
        default_factory=lambda: os.getenv(
            "NETBOX_URL", ""
        )
    )
    NETBOX_API_TOKEN: str = field(
        default_factory=lambda: os.getenv("NETBOX_API_TOKEN", "")
    )
    NETBOX_CACHE_TTL: int = 45  # seconds
    NETBOX_SUBNET: str = field(
        default_factory=lambda: os.getenv("NETBOX_SUBNET", "")
    )

    # ── Subnets (populated by installer via PERIMETER_SUBNETS JSON env var) ──
    SUBNETS: dict = field(default_factory=lambda: _parse_subnets_env())

    # ── Feature Toggles ──────────────────────────────────────────
    FEATURES: dict = field(default_factory=lambda: {
        "ansible": os.getenv("PERIMETER_FEATURE_ANSIBLE", "1") == "1",
        "certificates": os.getenv("PERIMETER_FEATURE_CERTS", "1") == "1",
        "dns": os.getenv("PERIMETER_FEATURE_DNS", "1") == "1",
        "ipam": os.getenv("PERIMETER_FEATURE_IPAM", "1") == "1",
        "vthunder": os.getenv("PERIMETER_FEATURE_VTHUNDER", "1") == "1",
        "audit": os.getenv("PERIMETER_FEATURE_AUDIT", "1") == "1",
        # Updates cockpit (node OS/k3s drift + ArgoCD pod drift). Opt-in: off
        # until ArgoCD creds are in place and the operator enables it.
        "updates": os.getenv("PERIMETER_FEATURE_UPDATES", "0") == "1",
        # Brief page for qbrain (the read-only daily brief); off unless qbrain is installed.
        "brief": os.getenv("PERIMETER_FEATURE_BRIEF", "0") == "1",
        # Checks page (OBS-16): ping hosts + URLs for /api/sd/probes; only useful with a Prometheus that reads it.
        "checks": os.getenv("PERIMETER_FEATURE_CHECKS", "0") == "1",
    })

    # ── DNS Domain ────────────────────────────────────────────────
    DNS_DOMAIN: str = field(
        default_factory=lambda: os.getenv("PERIMETER_DNS_DOMAIN", "")
    )

    # ── Pi-hole ─────────────────────────────────────────────────
    PIHOLE_URL: str = field(
        default_factory=lambda: os.getenv("PIHOLE_URL", "")
    )

    # ── ArgoCD (Updates page — pod track, READ-ONLY observe) ────
    # Perimeter NEVER mutates the cluster for pods: ArgoCD is the sole writer.
    # This token is scoped (applications get/list) and used only to observe.
    ARGOCD_SERVER: str = field(
        default_factory=lambda: os.getenv("ARGOCD_SERVER", "")
    )
    ARGOCD_AUTH_TOKEN: str = field(
        default_factory=lambda: os.getenv("ARGOCD_AUTH_TOKEN", "")
    )
    ARGOCD_VERIFY_SSL: bool = field(
        default_factory=lambda: os.getenv("ARGOCD_VERIFY_SSL", "1") == "1"
    )
    ARGOCD_CACHE_TTL: int = 30  # seconds — dashboard read cache

    # ── GitHub (Updates page — Renovate observe, READ-ONLY) ─────
    # Perimeter reads Renovate's PRs + dependency dashboard via the GitHub API
    # with a READ-scoped token. It never writes the repo (no merge, no commit).
    GITHUB_TOKEN: str = field(
        default_factory=lambda: os.getenv("PERIMETER_GITHUB_TOKEN", "")
    )
    GITHUB_REPO: str = field(
        default_factory=lambda: os.getenv("PERIMETER_GITHUB_REPO", "")
    )
    GITHUB_CACHE_TTL: int = 60  # seconds

    # ── Alerting dead-man's switch (observational; see helpers/heartbeat.py) ──
    # Perimeter is the outside observer for the in-cluster Alertmanager pipeline.
    # Both unset ⇒ feature dormant (POST 503s, checker no-ops). SOPS secrets.
    AM_HEARTBEAT_TOKEN: str = field(
        default_factory=lambda: os.getenv("PERIMETER_AM_HEARTBEAT_TOKEN", "")
    )
    # Bearer token Prometheus sends to GET /api/sd/hosts (unset = endpoint answers 503).
    SD_TOKEN: str = field(default_factory=lambda: os.getenv("PERIMETER_SD_TOKEN", ""))
    # Read-only Prometheus HTTP API, for the Checks page's status lights (blank = all unknown)
    PROMETHEUS_URL: str = field(default_factory=lambda: os.getenv("PERIMETER_PROMETHEUS_URL", ""))
    # Alertmanager's alert receiver for the Discord bot (OBS-12); empty = the endpoint answers 503
    AM_INTAKE_TOKEN: str = field(default_factory=lambda: os.getenv("PERIMETER_AM_INTAKE_TOKEN", ""))
    # MCP endpoint: one bearer token per client, "name:token,name:token" (empty = /mcp refuses everyone)
    MCP_TOKENS: str = field(default_factory=lambda: os.getenv("PERIMETER_MCP_TOKENS", ""))
    # OBS-13 runbooks: the bot's bearer token for POST /api/runbooks/run (empty = 503), the one Discord
    # user ID allowed to approve, and a kill switch ("0" refuses every run; the bot then hides buttons).
    RUNBOOK_TOKEN: str = field(default_factory=lambda: os.getenv("PERIMETER_RUNBOOK_TOKEN", ""))
    DISCORD_APPROVER_ID: str = field(default_factory=lambda: os.getenv("PERIMETER_DISCORD_APPROVER_ID", ""))
    RUNBOOKS_ENABLED: bool = field(default_factory=lambda: os.getenv("PERIMETER_RUNBOOKS_ENABLED", "1") == "1")
    DISCORD_WEBHOOK_URL: str = field(
        default_factory=lambda: os.getenv("PERIMETER_DISCORD_WEBHOOK_URL", "")
    )
    # qbrain's state dir (read-only to Perimeter) and the URL Discord messages link back to.
    QBRAIN_DIR: Path = field(
        default_factory=lambda: Path(os.getenv("PERIMETER_QBRAIN_DIR", "/var/lib/qbrain"))
    )
    BASE_URL: str = field(default_factory=lambda: os.getenv("PERIMETER_BASE_URL", "").rstrip("/"))

    # ── Certificates ────────────────────────────────────────────
    CERTBOT_EMAIL: str = field(
        default_factory=lambda: os.getenv("CERTBOT_EMAIL", "")
    )
    # How long certbot waits for DNS-01 TXT records to propagate before asking
    # the CA to validate. The cloudflare plugin defaults to 10s, which races
    # brand-new challenge names against Let's Encrypt's multi-perspective
    # validation and negative caching (NXDOMAIN) — 60s clears that margin.
    CERTBOT_DNS_PROPAGATION_SECONDS: int = field(
        default_factory=lambda: int(os.getenv("CERTBOT_DNS_PROPAGATION_SECONDS", "60"))
    )
    ALLOWED_CERT_FILES: frozenset = frozenset(
        {"cert.pem", "chain.pem", "fullchain.pem", "privkey.pem"}
    )

    # ── Logging ────────────────────────────────────────────────
    LOG_LEVEL: str = field(
        default_factory=lambda: os.getenv("LOG_LEVEL", "INFO")
    )
    LOG_FILE: str = "perimeter.log"
    LOG_MAX_BYTES: int = 10 * 1024 * 1024  # 10 MB per file
    LOG_BACKUP_COUNT: int = 5              # keep 5 rotated files

    # ── Loki (audit logging) ──────────────────────────────────
    LOKI_URL: str = field(
        default_factory=lambda: os.getenv("LOKI_URL", "")
    )

    # ── Redis / Celery ─────────────────────────────────────────
    REDIS_URL: str = field(
        default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0")
    )
    CELERY_BROKER_URL: str = field(
        default_factory=lambda: os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    )
    CELERY_RESULT_BACKEND: str = field(
        default_factory=lambda: os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/1")
    )

    # ── Flask ───────────────────────────────────────────────────
    FLASK_HOST: str = field(default_factory=lambda: os.getenv("FLASK_HOST", "0.0.0.0"))
    FLASK_PORT: int = field(default_factory=lambda: int(os.getenv("FLASK_PORT", "8080")))
    # Only these sources (the reverse proxy) may talk to Flask directly; empty = allow all.
    ALLOWED_SOURCES: list = field(default_factory=_parse_allowed_sources)
    VERIFY_SSL: bool = False

    def __post_init__(self) -> None:
        # Ensure Path types
        self.ROOT_DIR = Path(self.ROOT_DIR)
        self.DOCKER_COMPOSE_DIR = Path(self.DOCKER_COMPOSE_DIR)

        # Derived paths from ROOT_DIR
        self.SCRIPTS_DIR = self.ROOT_DIR / "scripts"
        self.LINUX_SCRIPT_DIR = self.SCRIPTS_DIR / "linux"
        self.VTHUNDER_SCRIPT_DIR = self.SCRIPTS_DIR / "vthunder"
        self.HELPERS_SCRIPT_DIR = self.SCRIPTS_DIR / "helpers"
        self.PLAYBOOK_DIR = self.ROOT_DIR / "playbooks"
        self.PLAYBOOK_TEMPLATE_DIR = self.ROOT_DIR / "playbook_templates"
        self.TERRAFORM_DIR = self.ROOT_DIR / "terraform"   # Terraform *code* (*.tf, modules/)
        self.WEB_DIR = self.ROOT_DIR / "web"

        # Everything the app WRITES lives under STATE_DIR, so the code tree can be
        # root-owned and read-only to the service. Default = ROOT_DIR (the old
        # single-tree layout); installs set PERIMETER_STATE_DIR=/var/lib/perimeter.
        self.STATE_DIR = Path(os.getenv("PERIMETER_STATE_DIR") or self.ROOT_DIR)
        self.INVENTORY_DIR = self.STATE_DIR / "inventories"
        # Monitoring coverage decisions (bucket/method per guest + static hosts): /api/sd/probes
        self.COVERAGE_FILE = self.STATE_DIR / "coverage.yml"
        self.CERTIFICATE_DIR = self.STATE_DIR / "certificates"
        self.DB_PATH = self.STATE_DIR / "state" / "updates.db"
        self.RUN_LOG_DIR = self.STATE_DIR / "state" / "run_logs"
        self.LOG_DIR = self.STATE_DIR / "logs"
        self.DATA_DIR = self.STATE_DIR / "data"
        self.VM_TRACK_FILE = self.STATE_DIR / "vm_track.json"
        # Generated (cert) and operator-added playbooks; the code's playbooks stay read-only.
        self.GENERATED_PLAYBOOK_DIR = self.STATE_DIR / "playbooks"
        # Terraform runs here (utils.terraform_runner.tf_workspace): state, tfvars,
        # credentials and .terraform/ land in it; the *.tf files are symlinked in.
        self.TF_WORK_DIR = self.STATE_DIR / "terraform"

        self.TF_LINUX_STATE_PATH = self.TF_WORK_DIR / "linux_vm" / "terraform-linux.tfstate"
        self.TF_VTHUNDER_STATE_PATH = self.TF_WORK_DIR / "vthunder_vm" / "terraform-vthunder.tfstate"
        self.TF_VYOS_STATE_PATH = self.TF_WORK_DIR / "vyos_vm" / "terraform.tfstate"
        self.TF_LINUX_TFVARS_PATH = self.TF_WORK_DIR / "linux_vm" / "perimeter-linux.auto.tfvars.json"
        self.TF_VTHUNDER_TFVARS_PATH = self.TF_WORK_DIR / "vthunder_vm" / "perimeter-vthunder.auto.tfvars.json"
        self.TF_VYOS_TFVARS_PATH = self.TF_WORK_DIR / "vyos_vm" / "perimeter-vyos.auto.tfvars.json"

    @property
    def cert_domains(self) -> Dict[str, dict]:
        """Certificate domain configuration — populated via PERIMETER_CERT_DOMAINS env var."""
        domains_str = os.getenv("PERIMETER_CERT_DOMAINS", "")
        if not domains_str:
            return {}
        domains = [d.strip() for d in domains_str.split(",") if d.strip()]
        result = {}
        for domain in domains:
            service_name = f"certbot-{domain.replace('.', '-')}"
            result[domain] = {
                "compose_dir": str(self.DOCKER_COMPOSE_DIR / domain),
                "service": service_name,
                "cert_path": str(self.CERTIFICATE_DIR / domain),
            }
        return result

    def pm_headers(self) -> Dict[str, str]:
        """Build Proxmox API authorization headers."""
        if not self.PM_API_TOKEN_ID or not self.PM_API_TOKEN_SECRET:
            return {}
        return {
            "Authorization": f"PVEAPIToken={self.PM_API_TOKEN_ID}={self.PM_API_TOKEN_SECRET}"
        }

    def netbox_headers(self) -> Dict[str, str]:
        """Build Netbox API authorization headers."""
        if not self.NETBOX_API_TOKEN:
            return {}
        return {
            "Authorization": f"Token {self.NETBOX_API_TOKEN}",
            "Accept": "application/json",
        }

    @property
    def argocd_base_url(self) -> str:
        """ArgoCD API base URL, derived from ARGOCD_SERVER (accepts bare host
        or full URL). Empty string when unconfigured."""
        server = (self.ARGOCD_SERVER or "").strip().rstrip("/")
        if not server:
            return ""
        if not server.startswith(("http://", "https://")):
            server = f"https://{server}"
        return f"{server}/api/v1"

    def argocd_headers(self) -> Dict[str, str]:
        """Build ArgoCD API authorization headers (bearer token)."""
        if not self.ARGOCD_AUTH_TOKEN:
            return {}
        return {
            "Authorization": f"Bearer {self.ARGOCD_AUTH_TOKEN}",
            "Accept": "application/json",
        }

    def github_headers(self) -> Dict[str, str]:
        """Build GitHub API authorization headers (read-only token)."""
        if not self.GITHUB_TOKEN:
            return {}
        return {
            "Authorization": f"Bearer {self.GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }


# Singleton instance — import this from other modules
cfg = Config()


def subnet_for_ip(ip: str) -> dict | None:
    """Look up subnet config (gateway, dns, cidr) for a given IP.

    Returns dict with 'gateway', 'dns', 'cidr', 'network' keys, or None if no match.
    """
    import ipaddress
    try:
        addr = ipaddress.IPv4Address(ip.split("/")[0])
    except (ipaddress.AddressValueError, ValueError):
        return None
    for network_str, conf in cfg.SUBNETS.items():
        net = ipaddress.IPv4Network(network_str)
        if addr in net:
            return {
                "gateway": conf["gateway"],
                "dns": conf["dns"],
                "cidr": str(net.prefixlen),
                "network": network_str,
            }
    return None
