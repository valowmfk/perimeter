"""
Keep vThunder certs current from Perimeter's certbot store. No config file: targets come
from the devices themselves.

  VIP:  any ssl-cert in any partition named like a Perimeter cert (domain, dots -> _, * -> wildcard)
  mgmt: the Perimeter cert named exactly like the vThunder's FQDN (its management HTTPS)

Both uploads replace cert and key together (VIP as PFX, mgmt as .tgz): ACOS rejects a new cert
that doesn't match the stored key, and certbot makes a new key at every renewal.

A cert is uploaded only when the one on disk is newer than what the device has (no downgrades),
then read back to verify. Results feed perimeter_vthunder_cert_expiry_days via Redis.
"""

from __future__ import annotations

import json
import socket
import ssl
import time
from datetime import timezone

import redis
from cryptography import x509

from axapi.client import AxapiClient
from axapi.utils import qlog, qlog_error, qlog_success
from config import cfg

COMPONENT = "VTH-CERT"
EXPIRY_KEY = "perimeter:metrics:vthunder_cert_expiry"   # hash "vm|cert|kind" -> not_after ts


def cert_name(domain: str) -> str:
    """ACOS file name Perimeter uses for a domain's cert (same rule as the Certificates page)."""
    return domain.replace(".", "_").replace("*", "wildcard")


def _leaf(pem: bytes) -> tuple[int, float]:
    """(serial, not_after ts) of the first cert in a PEM."""
    c = x509.load_pem_x509_certificate(pem)
    return c.serial_number, c.not_valid_after.replace(tzinfo=timezone.utc).timestamp()


def local_certs() -> dict[str, dict]:
    """Perimeter's certs by ACOS name: domain, files, serial, not_after."""
    out = {}
    for pem in cfg.CERTIFICATE_DIR.glob("*/live/*/cert.pem"):
        try:
            serial, not_after = _leaf(pem.read_bytes())
        except (OSError, ValueError):
            continue
        out[cert_name(pem.parent.name)] = {"domain": pem.parent.name, "dir": pem.parent,
                                           "serial": serial, "not_after": not_after}
    return out


def served_cert(host: str, port: int = 443) -> tuple[int, float]:
    """(serial, not_after) of the cert a host serves over HTTPS (no validation: we're reading it)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=10) as sock, ctx.wrap_socket(sock, server_hostname=host) as tls:
        return _leaf(ssl.DER_cert_to_PEM_cert(tls.getpeercert(binary_form=True)).encode())


def _device_certs(client: AxapiClient) -> dict[str, tuple[int, float]]:
    """name -> (serial, not_after) for the active partition's certs."""
    certs = client.get("/axapi/v3/slb/ssl-cert/oper").get("ssl-cert", {}).get("oper", {}).get("ssl-certs", [])
    return {c["name"]: (int(c.get("serial", "0"), 16), float(c.get("notafter-number", 0)))
            for c in certs if c.get("name")}


def _pfx(local: dict, password: str) -> bytes:
    """Key + leaf + chain as one PKCS#12 blob (in memory only)."""
    import re
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    pems = re.findall(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----",
                      (local["dir"] / "fullchain.pem").read_bytes(), re.S)
    certs = [x509.load_pem_x509_certificate(p) for p in pems]
    key = serialization.load_pem_private_key((local["dir"] / "privkey.pem").read_bytes(), None)
    return pkcs12.serialize_key_and_certificates(None, key, certs[0], certs[1:] or None,
                                                 serialization.BestAvailableEncryption(password.encode()))


def _upload_vip(client: AxapiClient, name: str, local: dict) -> None:
    """Cert and key in one PFX import: ACOS checks a new cert against the stored key of the
    same name, and certbot makes a new key each renewal, so separate cert/key uploads fail."""
    import secrets
    password = secrets.token_urlsafe(16)  # protects the blob in transit only; never stored
    client.upload("/axapi/v3/file/ssl-cert",
                  {"ssl-cert": {"file": name, "action": "import", "file-handle": f"{name}.pfx",
                                "certificate-type": "pfx", "pfx-password": password}},
                  f"{name}.pfx", _pfx(local, password))


def _upload_mgmt(client: AxapiClient, host: str, local: dict) -> None:
    """Management HTTPS cert: a .tgz holding <fqdn>.crt (chain) and <fqdn>.key, the only upload
    form aXAPI takes for it (web-service/secure/certificate only fetches from a URL). ACOS
    restarts the web service by itself after the import."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, src in ((f"{host}.crt", "fullchain.pem"), (f"{host}.key", "privkey.pem")):
            data = (local["dir"] / src).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    client.upload("/axapi/v3/file/web-service-cert-key",
                  {"web-service-cert-key": {"file-handle": f"{host}.tgz"}}, f"{host}.tgz", buf.getvalue())


def sync_host(host: str, creds: dict, local: dict[str, dict], dry_run: bool = False) -> tuple[list, list]:
    """Bring one vThunder's VIP and mgmt certs up to date.

    Returns (expiry rows (vm, cert, kind, not_after) as now on the device, errors).
    """
    vm = host.split(".")[0]
    rows, errors = [], []
    with AxapiClient(host=host, username=creds["username"], password=creds["password"], port=creds["port"],
                     component=COMPONENT) as client:
        client.login()
        partitions = ["shared"] + [p["partition-name"] for p in client.get("/axapi/v3/partition").get("partition-list", [])]
        for part in partitions:
            client.post(f"/axapi/v3/active-partition/{part}", body={})
            for name, (serial, not_after) in _device_certs(client).items():
                mine = local.get(name)
                if not mine:
                    continue  # not a Perimeter cert: never touched
                if mine["serial"] != serial and mine["not_after"] > not_after:
                    qlog(COMPONENT, f"{vm}/{part}: {name} expires {time.strftime('%Y-%m-%d', time.gmtime(not_after))} "
                                    f"on the device, newer on disk — uploading{' (dry run)' if dry_run else ''}")
                    if not dry_run:
                        try:
                            _upload_vip(client, name, mine)
                            serial, not_after = _device_certs(client).get(name, (0, 0))
                            if serial != mine["serial"]:
                                raise RuntimeError("device still has the old cert after upload")
                            qlog_success(COMPONENT, f"{vm}/{part}: {name} updated")
                        except Exception as exc:
                            errors.append(f"{vm}/{part}/{name}: {exc}")
                            qlog_error(COMPONENT, f"{vm}/{part}: {name} upload failed: {exc}")
                rows.append((vm, name, "vip", not_after))
        client.post("/axapi/v3/active-partition/shared", body={})

        mine = local.get(cert_name(host))
        if mine:
            try:
                serial, not_after = served_cert(host, creds["port"])
                if mine["serial"] != serial and mine["not_after"] > not_after:
                    qlog(COMPONENT, f"{vm}: management cert expires {time.strftime('%Y-%m-%d', time.gmtime(not_after))}, "
                                    f"newer on disk — uploading{' (dry run)' if dry_run else ''}")
                    if not dry_run:
                        _upload_mgmt(client, host, mine)
                        for _ in range(12):  # the web service restarts itself: give it up to a minute
                            time.sleep(5)
                            try:
                                serial, not_after = served_cert(host, creds["port"])
                                if serial == mine["serial"]:
                                    break
                            except OSError:
                                continue
                        if serial != mine["serial"]:
                            raise RuntimeError("still serving the old cert a minute after upload")
                        qlog_success(COMPONENT, f"{vm}: management cert updated")
                rows.append((vm, cert_name(host), "mgmt", not_after))
            except Exception as exc:
                errors.append(f"{vm}/mgmt: {exc}")
                qlog_error(COMPONENT, f"{vm}: management cert failed: {exc}")
    return rows, errors


def store_expiry(vm: str, rows: list) -> None:
    """Replace one vThunder's exported expiry rows (an unreachable one keeps its last rows)."""
    r = redis.Redis.from_url(cfg.REDIS_URL)
    old = [k for k in r.hkeys(EXPIRY_KEY) if k.decode().startswith(f"{vm}|")]
    pipe = r.pipeline()
    if old:
        pipe.hdel(EXPIRY_KEY, *old)
    if rows:
        pipe.hset(EXPIRY_KEY, mapping={f"{v}|{cert}|{kind}": ts for v, cert, kind, ts in rows})
    pipe.execute()


def expiry_rows() -> list[tuple[str, str, str, float]]:
    r = redis.Redis.from_url(cfg.REDIS_URL)
    return [(*k.decode().split("|", 2), float(v)) for k, v in r.hgetall(EXPIRY_KEY).items()]


def vthunder_hosts() -> dict[str, str]:
    """FQDN -> inventory group for every vThunder in the inventory."""
    import yaml
    from utils.inventory_yaml import INVENTORY_YAML
    inv = yaml.safe_load(INVENTORY_YAML.read_text()) or {}
    return {h: g for g, body in inv.items() if g.endswith("_vthunder") and g != "all_vthunder"
            for h in ((body or {}).get("hosts") or {})}

