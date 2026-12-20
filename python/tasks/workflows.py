"""Celery tasks for long-running workflows.

Wraps subprocess calls and publishes stdout to Redis pub/sub
for SSE streaming to the browser.
"""

import ctypes
import os
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone

import redis

from axapi.utils import qlog_warning
from utils.qlog import get_correlation_id
from celery_app import celery
from config import cfg

_redis = redis.Redis.from_url(cfg.REDIS_URL)

RUN_LOG_DIR = cfg.RUN_LOG_DIR

# Deadlines. A subprocess is killed at its timeout by a watchdog (the read loop can't
# time out by itself); the Celery hard limit sits above it; the node-update lock TTL
# above that, so a lock can never expire while its run is still alive.
SUBPROCESS_TIMEOUT = 3600
NODE_UPDATE_TIMEOUT = 6 * 3600
NODE_UPDATE_LOCK_TTL = NODE_UPDATE_TIMEOUT + 900
FLEET_MAX_VMS = 20  # matches the /api/fleet/deploy limit

try:
    _libc = ctypes.CDLL("libc.so.6", use_errno=True)
except OSError:  # non-glibc: children just won't get the parent-death signal
    _libc = None


def _die_with_parent():
    """Runs in the child before exec: SIGKILL it if the worker dies (Celery hard time
    limit, revoke), so a killed task never leaves terraform/ansible running."""
    if _libc is not None:
        _libc.prctl(1, signal.SIGKILL)  # 1 = PR_SET_PDEATHSIG


def release_lock(key, token):
    """Delete a lock only if this run still owns it (never another run's lock)."""
    _redis.eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0",
                1, key, token)


def new_lock_token():
    return uuid.uuid4().hex
RUN_LOG_MAX_AGE_DAYS = 30

# When this worker process started — the alerting heartbeat check stays quiet for
# its first GRACE_SECONDS so a Perimeter restart never pages (in-memory on purpose).
_WORKER_START = datetime.now(timezone.utc)

# Job failure counter: a small fixed set of types (Prometheus label values)
JOB_FAILURES_KEY = "perimeter:metrics:job_failures"
JOB_TYPES = {
    "perimeter.provision_vm": "provision",
    "perimeter.destroy_vm": "destroy",
    "perimeter.bootstrap_vm": "bootstrap",
    "perimeter.run_playbook": "playbook",
    "perimeter.run_node_update": "node-update",
    "perimeter.refresh_template": "template-refresh",
    "perimeter.run_fleet": "fleet-deploy",
    "perimeter.cert_sync": "cert-deploy",
}


def _prune_run_logs(log_dir, max_age_days=RUN_LOG_MAX_AGE_DAYS):
    """Delete run logs older than max_age_days (bounds disk; best-effort)."""
    cutoff = time.time() - max_age_days * 86400
    try:
        for p in log_dir.glob("*.log"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _run_subprocess(task, cmd, cwd, env_extra=None, channel=None, capture_recap=False,
                    task_id=None, timeout=SUBPROCESS_TIMEOUT, command_label=None):
    """Run a subprocess and publish stdout to Redis pub/sub.

    Args:
        task: Celery task instance (for self.request.id)
        cmd: Command list to execute
        cwd: Working directory
        env_extra: Additional environment variables
        channel: Redis pub/sub channel (defaults to perimeter:task:<task_id>)
        capture_recap: keep the final Ansible "PLAY RECAP" block (bounded — only
            the last recap's host lines) and return it as result["recap"]
        task_id: job id to use instead of task.request.id (fleet VMs share one task)
        timeout: seconds before the subprocess is killed
        command_label: job-list summary (default: first 3 argv items)

    Returns:
        dict with returncode and status (+ recap when capture_recap)
    """
    task_id = task_id or task.request.id
    pub_channel = channel or f"perimeter:task:{task_id}"

    env = os.environ.copy()
    # Propagate SOPS key
    if "SOPS_AGE_KEY_FILE" not in env:
        age_key = os.path.expanduser("~/.config/sops/age/keys.txt")
        if os.path.exists(age_key):
            env["SOPS_AGE_KEY_FILE"] = age_key

    # Use the repo ansible.cfg explicitly (tunes the SSH control-persist pool).
    # Harmless for non-ansible subprocesses, which ignore ANSIBLE_CONFIG.
    ansible_cfg = cfg.ROOT_DIR / "ansible.cfg"
    if "ANSIBLE_CONFIG" not in env and ansible_cfg.exists():
        env["ANSIBLE_CONFIG"] = str(ansible_cfg)

    if env_extra:
        env.update(env_extra)
    # The queuing request's id (set at task start), so the trace begins at the web AUDIT line
    env["PERIMETER_CORRELATION_ID"] = get_correlation_id() or task_id

    # Store task metadata in Redis for job listing
    _redis.hset(f"perimeter:job:{task_id}", mapping={
        "status": "running",
        "started_at": str(time.time()),
        "command": command_label or " ".join(cmd[:3]),  # brief command summary
        "channel": pub_channel,
    })
    _redis.expire(f"perimeter:job:{task_id}", 7200)  # 2 hour TTL

    recap_lines = []
    in_recap = False

    # Durable run log: tee stdout to state/run_logs/<task_id>.log so the UI can
    # recover the full output after an SSE drop (e.g. Traefik rescheduling the
    # ingress mid-run) and so history can show a past run's complete log. Keyed
    # by task_id, which record_start also stores as the run row's session_id.
    # Best-effort — a logging failure must never fail the run.
    log_fh = None
    try:
        RUN_LOG_DIR.mkdir(parents=True, exist_ok=True)
        _prune_run_logs(RUN_LOG_DIR)
        log_fh = open(RUN_LOG_DIR / f"{task_id}.log", "a", encoding="utf-8")
    except OSError:
        log_fh = None

    proc = None
    watchdog = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=cwd,
            env=env,
            preexec_fn=_die_with_parent,
        )

        def _timeout_kill():
            _redis.publish(pub_channel, f"[PERIMETER] ERROR: Process killed after {timeout}s timeout")
            proc.kill()
        watchdog = threading.Timer(timeout, _timeout_kill)
        watchdog.daemon = True
        watchdog.start()

        for line in proc.stdout:
            s = line.rstrip()
            _redis.publish(pub_channel, s)
            if log_fh is not None:
                try:
                    log_fh.write(s + "\n")
                    log_fh.flush()
                except OSError:
                    pass
            if capture_recap:
                if "PLAY RECAP" in s:
                    in_recap, recap_lines = True, []   # keep only the final recap
                elif in_recap and s.strip():
                    recap_lines.append(s)

        proc.wait()
        returncode = proc.returncode
        status = "success" if returncode == 0 else "failed"

    except Exception as e:
        _redis.publish(pub_channel, f"[PERIMETER] ERROR: {e}")
        returncode = 1
        status = "error"
    finally:
        # Also on SoftTimeLimitExceeded / revoke, which skip the except above.
        if watchdog is not None:
            watchdog.cancel()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()

    # Signal completion
    _redis.publish(pub_channel, "__COMPLETE__")

    # perimeter_job_failures_total{type} (served by Flask's /metrics from this hash)
    if status != "success":
        _redis.hincrby(JOB_FAILURES_KEY, JOB_TYPES.get(task.name, "other"), 1)

    # Update job metadata
    _redis.hset(f"perimeter:job:{task_id}", mapping={
        "status": status,
        "finished_at": str(time.time()),
        "returncode": str(returncode),
    })

    if log_fh is not None:
        try:
            log_fh.close()
        except OSError:
            pass

    result = {"returncode": returncode, "status": status, "task_id": task_id}
    if capture_recap:
        result["recap"] = "\n".join(recap_lines)
    return result


# ── VM Provisioning ──────────────────────────────────────

@celery.task(bind=True, name="perimeter.provision_vm")
def provision_vm(self, hostname, ip, vm_id, template, cpu, ram, disk, node,
                 vm_type, acos_version, bridges, template_id=0, include_dotfiles=True):
    """Provision a VM (Linux, vThunder, or VyOS)."""
    root_dir = str(cfg.ROOT_DIR)
    work_dir = os.path.join(root_dir, "python")

    import json
    cmd = [
        "python3", f"workflows/provision_{vm_type}.py",
        hostname, ip, str(vm_id), template, str(template_id),
        str(cpu), str(ram), str(disk), node,
        vm_type, acos_version or "", json.dumps(bridges),
    ]

    # Read by playbooks/01-linux-bootstrap.yml (dotfiles + zsh login shell plays).
    return _run_subprocess(self, cmd, work_dir,
                           env_extra={"PERIMETER_INCLUDE_DOTFILES": "1" if include_dotfiles else "0"})


# ── VM Destroy ───────────────────────────────────────────

@celery.task(bind=True, name="perimeter.destroy_vm")
def destroy_vm(self, vm_id):
    """Destroy a VM by VMID."""
    root_dir = str(cfg.ROOT_DIR)
    work_dir = os.path.join(root_dir, "python")

    cmd = ["python3", "workflows/destroy_vm.py", str(vm_id)]

    return _run_subprocess(self, cmd, work_dir)


# ── VM Bootstrap ─────────────────────────────────────────

@celery.task(bind=True, name="perimeter.bootstrap_vm")
def bootstrap_vm(self, hostname, ip):
    """Re-run bootstrap on an existing VM."""
    root_dir = str(cfg.ROOT_DIR)
    work_dir = os.path.join(root_dir, "python")

    cmd = ["python3", "workflows/bootstrap_linux.py", hostname, ip]

    return _run_subprocess(self, cmd, work_dir)


# ── Playbook Execution ───────────────────────────────────

def _playbook_is_localhost_only(playbook_path) -> bool:
    """True only if EVERY play in the playbook targets localhost. Used to decide
    whether `-l <group>` is meaningful: a localhost-only playbook limited to a
    group (which has no localhost) would run nothing, so we skip the limit there.

    Parses YAML rather than scanning text — a substring check matched the literal
    `hosts: localhost` inside a COMMENT in updates-check.yml (a hosts:all play),
    wrongly dropped the limit, and ran the drift check against the whole
    inventory. Parse failure → False (apply the limit; the common, safe case)."""
    try:
        import yaml
        with open(playbook_path) as f:
            plays = yaml.safe_load(f)
    except Exception:
        return False
    if not isinstance(plays, list):
        return False
    hosts_vals = [str(p["hosts"]).strip() for p in plays
                  if isinstance(p, dict) and "hosts" in p]
    return bool(hosts_vals) and all(h in ("localhost", "127.0.0.1") for h in hosts_vals)


@celery.task(bind=True, name="perimeter.run_playbook")
def run_playbook(self, playbook_path, inventory_path, group="", verbosity="",
                 ssh_key="~/.ssh/ansible_perimeter"):
    """Execute an Ansible playbook."""
    cmd = [
        "ansible-playbook",
        "-i", inventory_path,
        "--private-key", os.path.expanduser(ssh_key),
        playbook_path,
    ]

    # Scope to the selected inventory group, unless the playbook is localhost-only
    # (where a group limit would match nothing).
    if group and not _playbook_is_localhost_only(playbook_path):
        cmd.extend(["-l", group])

    if verbosity:
        cmd.append(verbosity)

    return _run_subprocess(self, cmd, str(cfg.ROOT_DIR))


# ── Node Update Execution (Updates page, Phase 2) ──────────

@celery.task(bind=True, name="perimeter.run_node_update",
             soft_time_limit=NODE_UPDATE_TIMEOUT + 300, time_limit=NODE_UPDATE_TIMEOUT + 600)
def run_node_update(self, playbook_path, inventory_path, group="",
                    extra_vars=None, lock_key=None, triggered_by="", lock_token=None):
    """Execute a node-update playbook with run history + kernel before/after.

    The route holds the concurrency lock; this task releases it when done.
    serial:1 lives in the playbook and is NEVER overridden here.
    """
    import json
    from helpers import run_history, node_updates

    task_id = self.request.id
    playbook_name = os.path.basename(playbook_path)
    run_id = None
    # Tag job metadata so the UI's global feed can surface UNATTENDED (scheduler-
    # fired) runs — which no drawer is listening for — without double-streaming
    # operator-triggered runs (those stay "ui").
    try:
        _redis.hset(f"perimeter:job:{task_id}", "triggered_by", triggered_by or "ui")
    except Exception:
        pass
    try:
        # Snapshot kernels before patching (best-effort — never fail the run)
        t0 = node_updates.utcnow_iso()
        before = {}
        try:
            node_updates.run_check_sync(group)
            before = node_updates.kernels_since(t0)
        except Exception:
            pass
        run_id = run_history.record_start(
            task_id, playbook_name, group,
            json.dumps(before) if before else None, triggered_by,
        )

        cmd = ["ansible-playbook", "-i", inventory_path,
               "--private-key", os.path.expanduser("~/.ssh/ansible_perimeter"),
               playbook_path]
        if group:
            cmd += ["-l", group]
        if extra_vars:
            cmd += ["--extra-vars", json.dumps(extra_vars)]

        result = _run_subprocess(self, cmd, str(cfg.ROOT_DIR), capture_recap=True,
                                 timeout=NODE_UPDATE_TIMEOUT)

        # Snapshot kernels after; reboot = any targeted host's kernel changed
        t1 = node_updates.utcnow_iso()
        after = {}
        try:
            node_updates.run_check_sync(group)
            after = node_updates.kernels_since(t1)
        except Exception:
            pass
        reboot = None
        if before and after:
            reboot = any(before.get(h) != after.get(h) for h in before)

        recap = run_history.parse_recap(result.get("recap", ""))
        if run_id is not None:
            run_history.record_end(
                run_id, result["status"],
                json.dumps(after) if after else None,
                reboot, str(result.get("returncode")),
                json.dumps(recap) if recap else None,
            )
        return result
    except Exception as e:
        if run_id is not None:
            try:
                run_history.record_end(run_id, "error", None, None, str(e))
            except Exception:
                pass
        raise
    finally:
        if lock_key and lock_token:
            try:
                release_lock(lock_key, lock_token)
            except Exception:
                pass


@celery.task(name="perimeter.scheduler_tick")
def scheduler_tick():
    """
    Celery Beat tick (every 60s): fire any due node-update schedules.

    Takes the per-group lock before dispatching (same guardrail as a manual run)
    and skips a group that's already running — a scheduled window never stacks
    on or overrides an in-flight run. serial:1 still lives in the playbook.
    """
    from helpers import scheduler, node_updates

    fired = []
    for s in scheduler.due_schedules():
        group = s["group_name"]
        playbook, err = node_updates.playbook_for_group(group)
        if err:
            qlog_warning("SCHEDULER", f"schedule '{s['name']}' skipped: {err}")
            scheduler.mark_fired(s["id"], ran=False)  # next window, not a retry every minute
            continue
        if scheduler.is_stale(s):
            qlog_warning("SCHEDULER", f"schedule '{s['name']}' skipped: window {s['next_run']} "
                                      f"passed more than {scheduler.STALE_AFTER} ago")
            scheduler.mark_fired(s["id"], ran=False)
            continue
        lock_key = f"perimeter:nodeupdate:lock:{group}"
        lock_token = new_lock_token()
        if not _redis.set(lock_key, lock_token, nx=True, ex=NODE_UPDATE_LOCK_TTL):
            continue  # a run is already active for this group — try next tick
        extra = {"allow_reboot": bool(s["allow_reboot"])}
        if s["min_uptime_minutes"] is not None:
            extra["min_uptime_minutes"] = s["min_uptime_minutes"]
        if group == "k8s_linux" and s["drain_timeout_seconds"] is not None:
            extra["drain_timeout_seconds"] = s["drain_timeout_seconds"]
        run_node_update.delay(
            playbook_path=str(cfg.PLAYBOOK_DIR / playbook),
            inventory_path=node_updates.DEFAULT_INVENTORY,
            group=group, extra_vars=extra, lock_key=lock_key, lock_token=lock_token,
            triggered_by=f"schedule:{s['name']}",
        )
        scheduler.mark_fired(s["id"])
        fired.append(s["id"])
    return {"fired": fired}


@celery.task(name="perimeter.alertmanager_heartbeat_check")
def alertmanager_heartbeat_check():
    """Beat tick (60s): page via Discord if the Alertmanager Watchdog heartbeat
    goes stale. No-op until its SOPS secrets (token + webhook) are set."""
    from helpers import heartbeat
    if not heartbeat.configured():
        return {"skipped": "not configured"}
    return heartbeat.evaluate_and_notify(process_start=_WORKER_START)


@celery.task(name="perimeter.drift_check")
def drift_check():
    """Beat tick (15 min): DNS/IPAM drift for Perimeter's own hosts, stored for /metrics."""
    from helpers import drift
    return drift.check()


@celery.task(name="perimeter.brief_notify_check")
def brief_notify_check():
    """Beat tick (5 min): post qbrain's digest to Discord when a new brief needs
    attention, a run failed, or no brief arrived for 26h. No-op unless the Brief
    feature and the Discord webhook are both set."""
    if not (cfg.FEATURES.get("brief") and cfg.DISCORD_WEBHOOK_URL):
        return {"skipped": "not configured"}
    from helpers import brief
    return brief.evaluate_and_notify()


# ── Template Refresh ─────────────────────────────────────

@celery.task(bind=True, name="perimeter.refresh_template")
def refresh_template(self, template_name, node="goldfinger"):
    """Refresh a Proxmox VM template."""
    root_dir = str(cfg.ROOT_DIR)

    cmd = [
        "python3", "-u",
        os.path.join(root_dir, "python", "workflows", "refresh_template.py"),
        template_name,
        "--node", node,
    ]

    return _run_subprocess(self, cmd, root_dir)


@celery.task(bind=True, name="perimeter.cert_sync")
def cert_sync(self):
    """Beat (daily): renew due certs, then push newer ones to every vThunder (VIP + management)."""
    root_dir = str(cfg.ROOT_DIR)
    cmd = ["python3", "-u", os.path.join(root_dir, "python", "workflows", "cert_sync.py")]
    return _run_subprocess(self, cmd, root_dir, command_label="cert sync")


@celery.task(name="perimeter.run_runbook", soft_time_limit=840, time_limit=870)  # under the lock TTL (900s)
def run_runbook(runbook, vm, proposal_id, approved_by, lock_token):
    """OBS-13: one approved runbook (routes/runbooks_bp.py reserved it). Never raises: a failed fix
    is a result for the Discord thread, not a PerimeterJobFailed alert."""
    # Every line goes through qlog, so it carries the approving request's correlation_id (the job trace)
    import traceback
    from axapi.utils import qlog, qlog_error
    target = f"{runbook}:{vm or '-'}"
    qlog("RUNBOOK", f"start {target} proposal={proposal_id} task={run_runbook.request.id}")
    try:
        from helpers import runbooks
        result = runbooks.ACTIONS[runbook](vm)
    except Exception as e:  # imports included: the lock must always be released
        qlog_error("RUNBOOK", f"{target} raised:\n{traceback.format_exc()}")
        result = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
    finally:
        try:
            from helpers import runbooks
            runbooks.release(lock_token)
        except Exception as e:  # the lock's TTL still frees it
            qlog_error("RUNBOOK", f"lock release failed: {type(e).__name__}: {e}")
    (qlog if result["ok"] else qlog_error)("RUNBOOK", f"{target} {'ok' if result['ok'] else 'failed'}: {result['detail']}")
    try:
        from routes.audit import audit_log
        audit_log("runbook_result", target, f"{'ok' if result['ok'] else 'failed'} proposal={proposal_id} "
                                            f"{result['detail'][:500]}", user=f"discord:{approved_by}")
    except Exception as e:
        qlog_error("RUNBOOK", f"audit log failed: {type(e).__name__}: {e}")
    return result


# ── Fleet Orchestrator ───────────────────────────────────

@celery.task(bind=True, name="perimeter.run_fleet",
             soft_time_limit=FLEET_MAX_VMS * SUBPROCESS_TIMEOUT + 300,
             time_limit=FLEET_MAX_VMS * SUBPROCESS_TIMEOUT + 600)
def run_fleet(self, fleet_id, vms):
    """Orchestrate fleet deployment — sequential within each VM type, parallel across types.

    Groups VMs by vm_type (terraform workspace), then runs each group sequentially
    to avoid Terraform state lock conflicts. Different types run in parallel via threading.
    """
    import json
    from collections import defaultdict
    from threading import Thread

    root_dir = str(cfg.ROOT_DIR)
    work_dir = os.path.join(root_dir, "python")

    # Group VMs by type
    type_groups = defaultdict(list)
    for i, vm in enumerate(vms):
        vm_type = vm.get("vm_type", "linux")
        type_groups[vm_type].append((i, vm))

    def run_group(vm_type, group_vms):
        """Run VMs of the same type sequentially; skip any the operator cancelled."""
        for idx, vm in group_vms:
            task_id = f"{fleet_id}-vm-{idx}"
            hostname = vm.get("hostname", "").strip()
            if _redis.hget(f"perimeter:job:{task_id}", "status") == b"cancelled":
                _redis.publish(f"perimeter:task:{task_id}", "[PERIMETER] Cancelled before start — skipped")
                _redis.publish(f"perimeter:task:{task_id}", "__COMPLETE__")
                continue

            cmd = [
                "python3", f"workflows/provision_{vm_type}.py",
                hostname,
                vm.get("ip", "").strip(),
                str(vm.get("vm_id", 0)),
                vm.get("template", ""),
                str(vm.get("template_id", 0)),
                str(vm.get("cpu", 2)),
                str(vm.get("ram", 4096)),
                str(vm.get("disk", 32)),
                vm.get("node", "goldfinger"),
                vm_type,
                vm.get("acos_version", ""),
                json.dumps(vm.get("bridges", ["vmbr0"])),
            ]
            _run_subprocess(self, cmd, work_dir, task_id=task_id,
                            command_label=f"provision {vm_type} {hostname}")

    # Set initial "queued" status for all VMs
    for i, vm in enumerate(vms):
        task_id = f"{fleet_id}-vm-{i}"
        _redis.hset(f"perimeter:job:{task_id}", mapping={
            "status": "queued",
            "started_at": str(time.time()),
            "command": f"provision {vm.get('vm_type', 'linux')} {vm.get('hostname', '')}",
            "channel": f"perimeter:task:{task_id}",
        })
        _redis.expire(f"perimeter:job:{task_id}", 7200)

    # Run each type group in a separate thread (parallel across types)
    threads = []
    for vm_type, group_vms in type_groups.items():
        t = Thread(target=run_group, args=(vm_type, group_vms), daemon=True)
        t.start()
        threads.append(t)

    # Wait for all groups to complete
    for t in threads:
        t.join()  # each VM is bounded by SUBPROCESS_TIMEOUT

    return {"fleet_id": fleet_id, "total": len(vms), "status": "complete"}
