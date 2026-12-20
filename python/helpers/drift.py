"""
DNS and IPAM drift for the hosts Perimeter manages (OBS-9).

Scope is Perimeter's own hosts only (Terraform workspaces + inventory hosts with an
ansible_host); hand-made Pi-hole and Netbox entries (printers, iDRACs, notes) are never
judged. A Celery Beat task runs check() and stores the result in Redis; Flask's /metrics
reads it (helpers.ops_metrics), since a gauge set in the worker would never be scraped.

  dns:  missing_record (no A record)  wrong_ip (record points elsewhere)  stale_record
  ipam: missing_ip (no Netbox entry)  wrong_ip (entry at another IP)     stale_ip

stale_*: destroy couldn't remove the record (remember_leftover); flagged until it's gone.
A source that can't be read keeps its last result and timestamp, so a broken check
shows up as an old timestamp rather than as "no drift".
"""

from __future__ import annotations

import json
import time

import redis
import yaml

from config import cfg

RESULT_KEY = "perimeter:drift:result"          # hash: check -> {"items": [[kind, vm]], "ok": ts}
LEFTOVER_KEY = "perimeter:drift:leftover:{}"   # set per check: "name|ip"


def _short(name: str) -> str:
    return (name or "").strip().lower().split(".")[0]


def managed_hosts() -> dict[str, str]:
    """vm (short name) -> IP for every host Perimeter manages."""
    from utils.inventory_yaml import INVENTORY_YAML
    from utils.tfvars_io import read_tfvars
    from utils.vm_types import all_vm_types

    hosts: dict[str, str] = {}
    for vt in all_vm_types():
        for key, conf in read_tfvars(vt.tfvars_path).get(vt.tfvars_section, {}).items():
            ip = str(conf.get("ipv4_address", "")).split("/")[0]
            if ip:
                hosts[_short(key)] = ip

    inv = yaml.safe_load(INVENTORY_YAML.read_text()) or {}

    def walk(group):
        for name, hv in ((group or {}).get("hosts") or {}).items():
            if (hv or {}).get("ansible_host"):
                hosts.setdefault(_short(name), str(hv["ansible_host"]))
        for child, cg in ((group or {}).get("children") or {}).items():
            walk(cg or inv.get(child))

    for group in inv.values():
        walk(group)
    return hosts


def compare(hosts: dict[str, str], records: list[tuple[str, str]], kinds: tuple[str, str],
            leftovers: set[str]) -> tuple[list[list[str]], set[str]]:
    """Drift items for one source, plus the leftovers that are gone (to forget).

    records: (ip, name) pairs from Pi-hole or Netbox. kinds: (missing, wrong_ip).
    A host is fine if any record has its name and IP; else wrong_ip if its name is there
    with another IP, else missing.
    """
    by_name: dict[str, set[str]] = {}
    for ip, name in records:
        by_name.setdefault(_short(name), set()).add(ip)
    items = []
    for vm, ip in sorted(hosts.items()):
        ips = by_name.get(vm, set())
        if ip not in ips:
            items.append([kinds[1] if ips else kinds[0], vm])
    gone = set()
    for entry in leftovers:
        name, ip = entry.split("|", 1)
        if ip in by_name.get(_short(name), set()):
            items.append([kinds[0].replace("missing", "stale"), _short(name)])
        else:
            gone.add(entry)
    return items, gone


def _redis():
    return redis.Redis.from_url(cfg.REDIS_URL)


def remember_leftover(check: str, name: str, ip: str) -> None:
    """Destroy couldn't remove this DNS record / Netbox entry: report it until it's gone."""
    try:
        _redis().sadd(LEFTOVER_KEY.format(check), f"{name}|{ip}")
    except redis.RedisError:
        pass  # best effort: never fail a destroy over drift bookkeeping


def check() -> dict:
    """Run both checks and store them. Returns {check: item count or 'unreadable'}."""
    from helpers.dns_manager import dns_list_records
    from helpers.netbox_ipam import netbox_list_ips

    hosts = managed_hosts()
    r = _redis()
    summary = {}
    for name, reader, kinds in (("dns", dns_list_records, ("missing_record", "wrong_ip")),
                                ("ipam", netbox_list_ips, ("missing_ip", "wrong_ip"))):
        records = reader()
        if records is None:
            summary[name] = "unreadable"
            continue
        key = LEFTOVER_KEY.format(name)
        leftovers = {m.decode() for m in r.smembers(key)}
        items, gone = compare(hosts, records, kinds, leftovers)
        if gone:
            r.srem(key, *gone)
        r.hset(RESULT_KEY, name, json.dumps({"items": items, "ok": time.time()}))
        summary[name] = len(items)
    return summary


def results() -> dict:
    """{check: {"items": [[kind, vm]], "ok": ts}} as last stored ({} before the first run)."""
    return {k.decode(): json.loads(v) for k, v in _redis().hgetall(RESULT_KEY).items()}
