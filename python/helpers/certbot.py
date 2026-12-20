"""The certbot container command, shared by the Certificates page and scheduled renewal."""

from __future__ import annotations

import os


def chown_hook() -> list[str]:
    """certbot runs as root in the container and writes privkey root-owned 0600, which this
    (non-root) service then can't read (download and vThunder deploy fail). Chown the tree back
    to the service user on issuance/renewal; numeric ids map to the host user via the bind mount."""
    return ["--deploy-hook", f"chown -R {os.getuid()}:{os.getgid()} /etc/letsencrypt"]


def compose_cmd(domain_config: dict, cert_args: list[str]) -> list[str]:
    """docker compose run of this base domain's certbot service (cfg.cert_domains[base])."""
    return [
        "docker", "compose",
        "-f", os.path.join(domain_config["compose_dir"], "docker-compose.yml"),
        "run", "--quiet-pull", "--rm", domain_config["service"],
    ] + cert_args


def renew_args() -> list[str]:
    """Renew every cert of this base domain that's due (certbot's own 30-day rule)."""
    return ["renew", "--non-interactive"] + chown_hook()
