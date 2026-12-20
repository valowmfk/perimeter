"""Celery application for Perimeter Automation Platform.

Provides async task execution for long-running operations:
VM provisioning, playbook runs, template refreshes, cert operations.
"""

import os
import sys

# Ensure python/ is on the path, and the repo root: tasks reuse routes.* helpers (Proxmox, audit log)
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(1, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from celery import Celery
from config import cfg

celery = Celery(
    "perimeter",
    broker=cfg.CELERY_BROKER_URL,
    backend=cfg.CELERY_RESULT_BACKEND,
)

celery.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    task_time_limit=3600,         # 1 hour hard limit
    task_soft_time_limit=3500,    # soft limit for graceful cleanup
    worker_prefetch_multiplier=1, # one task at a time per worker
    worker_concurrency=4,         # 4 parallel tasks
    result_expires=3600,          # results expire after 1 hour
    # Beat's run-state file belongs in the state dir, not the (read-only) code tree's cwd.
    beat_schedule_filename=str(cfg.STATE_DIR / "state" / "celerybeat-schedule"),
)
(cfg.STATE_DIR / "state").mkdir(parents=True, exist_ok=True)

# Celery Beat (embedded via `celery worker -B`): a once-a-minute tick that fires
# any due node-update schedules (Updates page, Phase 4). Dynamic schedules live
# in SQLite, so no beat reconfiguration/restart is needed to add or remove them.
celery.conf.beat_schedule = {
    "updates-scheduler-tick": {
        "task": "perimeter.scheduler_tick",
        "schedule": 60.0,
    },
    "alertmanager-heartbeat-check": {
        "task": "perimeter.alertmanager_heartbeat_check",
        "schedule": 60.0,
    },
    "brief-notify-check": {
        "task": "perimeter.brief_notify_check",
        "schedule": 300.0,
    },
    "drift-check": {
        "task": "perimeter.drift_check",
        "schedule": 900.0,
    },
    "cert-sync": {
        "task": "perimeter.cert_sync",
        "schedule": 86400.0,
    },
}

# Explicitly import task modules so they register with Celery
from celery.signals import before_task_publish, task_prerun, task_success
from utils.qlog import get_correlation_id, set_correlation_id


# One id per job, from the web request that queued it: its AUDIT line and the worker's lines share it.
@before_task_publish.connect
def _send_correlation_id(headers=None, **_):
    cid = get_correlation_id()
    if cid and headers is not None:
        headers.setdefault("perimeter_cid", cid)


# perimeter_schedule_last_success_timestamp_seconds: Beat tasks record their last clean finish.
SCHEDULE_OK_KEY = "perimeter:metrics:schedule_ok"
_BEAT_NAMES = {v["task"]: k for k, v in celery.conf.beat_schedule.items()}


@task_success.connect
def _record_schedule_success(sender=None, **_):
    name = _BEAT_NAMES.get(getattr(sender, "name", ""))
    if name:
        import time
        import redis
        redis.Redis.from_url(cfg.REDIS_URL).hset(SCHEDULE_OK_KEY, name, time.time())


# Jobs with no request behind them (beat schedules) use their own task id, as before.
@task_prerun.connect
def _adopt_correlation_id(task_id=None, task=None, **_):
    req = task.request if task else None
    cid = (getattr(req, "perimeter_cid", None) or (getattr(req, "headers", None) or {}).get("perimeter_cid")) if req else None
    set_correlation_id(cid or task_id or "")


import tasks.workflows  # noqa: F401
