#!/usr/bin/env python3
"""
Renew due certs (certbot), then bring every vThunder's VIP and management certs up to date.
Run daily by Celery Beat (perimeter.cert_sync) and by hand:

  python3 python/workflows/cert_sync.py [--no-renew] [--dry-run] [--host vth-auto.home.example]

Exits 1 if any renewal or device failed (counted as job_failures type cert-deploy).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

PYTHON_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = PYTHON_DIR.parent
for p in (PYTHON_DIR, ROOT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from axapi.errors import AxapiTransportError  # noqa: E402
from axapi.utils import qlog, qlog_error, qlog_success, qlog_warning  # noqa: E402
from config import cfg  # noqa: E402
from helpers import certbot, vthunder_certs  # noqa: E402
from utils.qlog import init_correlation_id_from_env  # noqa: E402

COMPONENT = vthunder_certs.COMPONENT


def renew() -> list[str]:
    """certbot renew per base domain; output streams straight to the job."""
    errors = []
    for base, conf in cfg.cert_domains.items():
        qlog(COMPONENT, f"Renewing due certs for {base}...")
        rc = subprocess.run(certbot.compose_cmd(conf, certbot.renew_args())).returncode
        if rc != 0:
            errors.append(f"renew {base}: certbot exit {rc}")
            qlog_error(COMPONENT, f"certbot renew failed for {base} (exit {rc})")
    return errors


def main() -> int:
    init_correlation_id_from_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-renew", action="store_true", help="skip certbot, only sync devices")
    ap.add_argument("--dry-run", action="store_true", help="report what would be uploaded, upload nothing")
    ap.add_argument("--host", help="only this vThunder (FQDN as in the inventory)")
    args = ap.parse_args()

    from routes.shared import get_vthunder_host_credentials

    errors = [] if args.no_renew or args.dry_run else renew()
    local = vthunder_certs.local_certs()
    hosts = vthunder_certs.vthunder_hosts()
    if args.host:
        hosts = {h: g for h, g in hosts.items() if h == args.host}
        if not hosts:
            qlog_error(COMPONENT, f"{args.host} is not a vThunder in the inventory")
            return 1

    for host, group in sorted(hosts.items()):
        creds = get_vthunder_host_credentials("inventory.yml", group, host)
        if not creds or not creds["password"]:
            errors.append(f"{host}: no credentials")
            qlog_error(COMPONENT, f"{host}: no credentials in the inventory/secrets")
            continue
        try:
            rows, errs = vthunder_certs.sync_host(host, creds, local, dry_run=args.dry_run)
        except AxapiTransportError as exc:  # stopped/unreachable: skip, keep its last expiry rows
            qlog_warning(COMPONENT, f"{host}: unreachable, skipped ({exc})")
            continue
        except Exception as exc:
            errors.append(f"{host}: {exc}")
            qlog_error(COMPONENT, f"{host}: {exc}")
            continue
        errors += errs
        if not args.dry_run:
            vthunder_certs.store_expiry(host.split(".")[0], rows)

    if errors:
        qlog_error(COMPONENT, f"Cert sync finished with {len(errors)} problem(s)")
        return 1
    qlog_success(COMPONENT, "Cert sync finished: every vThunder has the newest cert on disk")
    return 0


if __name__ == "__main__":
    sys.exit(main())
