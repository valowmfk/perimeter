"""
OBS-9 metrics on Perimeter's /metrics, read at scrape time from what the worker stored:

  perimeter_dns_drift{kind,vm} / perimeter_ipam_drift{kind,vm}   1 per drifting item (helpers.drift)
  perimeter_drift_check_last_success_timestamp_seconds{check}     0 = never succeeded
  perimeter_job_failures_total{type}                              every type present from 0
  perimeter_schedule_last_success_timestamp_seconds{schedule}     Beat tasks + node-update schedules
  perimeter_schedule_interval_seconds{schedule}
  perimeter_cert_expiry_days{name}                                certs Perimeter issued (negative = expired)
  perimeter_vthunder_cert_expiry_days{vm,cert,kind}               the same certs as found on each vThunder (vip|mgmt)
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import redis
from prometheus_client.core import REGISTRY, CounterMetricFamily, GaugeMetricFamily

from config import cfg

CERT_REFRESH_SECONDS = 600
_certs = {"read": 0.0, "days": {}}


def _cert_expiry_days() -> dict[str, float]:
    """name -> days left for each <cert dir>/<domain>/live/<name>/cert.pem (re-read every 10 min)."""
    if time.time() - _certs["read"] > CERT_REFRESH_SECONDS:
        from cryptography import x509
        days = {}
        for pem in cfg.CERTIFICATE_DIR.glob("*/live/*/cert.pem"):
            try:
                end = x509.load_pem_x509_certificate(pem.read_bytes()).not_valid_after.replace(tzinfo=timezone.utc)
            except (OSError, ValueError):
                continue
            days[pem.parent.name] = round((end - datetime.now(timezone.utc)).total_seconds() / 86400, 2)
        _certs.update(read=time.time(), days=days)
    return _certs["days"]


def _node_update_schedules() -> list[tuple[str, float, float]]:
    """(name, last success ts, interval s) per enabled schedule; never run -> its creation time."""
    from helpers import scheduler
    out = []
    for s in scheduler.list_schedules():
        if not s["enabled"]:
            continue
        stamp = s["last_run"] or s["created_at"]
        try:
            ts = datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except (TypeError, ValueError):
            ts = 0.0
        out.append((f"node-update:{s['name']}", ts, 86400.0 if s["frequency"] == "daily" else 604800.0))
    return out


class OpsCollector:
    def describe(self):
        """Names only: no Redis or disk reads at registration."""
        for name in ("perimeter_dns_drift", "perimeter_ipam_drift",
                     "perimeter_drift_check_last_success_timestamp_seconds",
                     "perimeter_schedule_last_success_timestamp_seconds",
                     "perimeter_schedule_interval_seconds", "perimeter_cert_expiry_days",
                     "perimeter_vthunder_cert_expiry_days"):
            yield GaugeMetricFamily(name, "")
        yield CounterMetricFamily("perimeter_job_failures", "")

    def collect(self):
        from celery_app import SCHEDULE_OK_KEY, celery
        from helpers import drift
        from tasks.workflows import JOB_FAILURES_KEY, JOB_TYPES

        r = redis.Redis.from_url(cfg.REDIS_URL)
        res = drift.results()
        ok = GaugeMetricFamily("perimeter_drift_check_last_success_timestamp_seconds",
                               "Unix time the drift check last read its source (0 = never)", labels=["check"])
        for check in ("dns", "ipam"):
            g = GaugeMetricFamily(f"perimeter_{check}_drift", f"1 per {check} drift item on a Perimeter host",
                                  labels=["kind", "vm"])
            for kind, vm in res.get(check, {}).get("items", []):
                g.add_metric([kind, vm], 1)
            yield g
            ok.add_metric([check], res.get(check, {}).get("ok", 0))
        yield ok

        fails = {k.decode(): int(v) for k, v in r.hgetall(JOB_FAILURES_KEY).items()}
        c = CounterMetricFamily("perimeter_job_failures", "Jobs that ended unsuccessfully", labels=["type"])
        for t in sorted(set(JOB_TYPES.values()) | {"other"} | set(fails)):
            c.add_metric([t], fails.get(t, 0))
        yield c

        seen = {k.decode(): float(v) for k, v in r.hgetall(SCHEDULE_OK_KEY).items()}
        last = GaugeMetricFamily("perimeter_schedule_last_success_timestamp_seconds",
                                 "Unix time a schedule last succeeded (0 = not since Redis was reset)",
                                 labels=["schedule"])
        every = GaugeMetricFamily("perimeter_schedule_interval_seconds", "How often a schedule should succeed",
                                  labels=["schedule"])
        rows = [(n, seen.get(n, 0.0), float(e["schedule"])) for n, e in celery.conf.beat_schedule.items()]
        for name, ts, interval in rows + _node_update_schedules():
            last.add_metric([name], ts)
            every.add_metric([name], interval)
        yield last
        yield every

        from helpers.vthunder_certs import expiry_rows
        served = GaugeMetricFamily("perimeter_vthunder_cert_expiry_days",
                                   "Days until a cert on a vThunder expires, as last read from the device",
                                   labels=["vm", "cert", "kind"])
        now = time.time()
        for vm, cert, kind, ts in sorted(expiry_rows()):
            served.add_metric([vm, cert, kind], round((ts - now) / 86400, 2))
        yield served

        certs = GaugeMetricFamily("perimeter_cert_expiry_days", "Days until a Perimeter-issued cert expires",
                                  labels=["name"])
        for name, days in sorted(_cert_expiry_days().items()):
            certs.add_metric([name], days)
        yield certs


REGISTRY.register(OpsCollector())  # imported once, by Flask's /metrics
