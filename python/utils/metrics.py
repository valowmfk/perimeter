"""Prometheus metrics for Perimeter Automation Platform.

Only metrics the Flask process updates belong here: /metrics is served by Flask,
so a counter bumped in the Celery worker process would never be scraped.
"""

from prometheus_client import Counter, Histogram, Gauge

# ── HTTP Request Metrics ──────────────────────────────────────
HTTP_REQUESTS = Counter(
    "perimeter_http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status"],
)
HTTP_DURATION = Histogram(
    "perimeter_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "endpoint"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

# ── Certificate Deployments ───────────────────────────────────
CERT_DEPLOYS = Counter(
    "perimeter_cert_deploys_total",
    "Total certificate deployments",
    ["status"],
)

# ── VIP Operations ────────────────────────────────────────────
VIP_OPERATIONS = Counter(
    "perimeter_vip_operations_total",
    "Total VIP create/destroy operations",
    ["action", "status"],
)

# ── System Health ─────────────────────────────────────────────
PROXMOX_UP = Gauge(
    "perimeter_proxmox_up",
    "Proxmox cluster reachability (1=up, 0=down)",
)
PIHOLE_UP = Gauge(
    "perimeter_pihole_up",
    "Pi-hole reachability (1=up, 0=down)",
)

# ── Alerting dead-man's switch ────────────────────────────────
ALERTMANAGER_HEARTBEAT_AGE = Gauge(
    "perimeter_alertmanager_heartbeat_age_seconds",
    "Seconds since the last Alertmanager Watchdog heartbeat (NaN before the first)",
)
