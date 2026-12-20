"""
POST /api/runbooks/run (OBS-13): the Discord bot asks Perimeter to run one approved runbook.

Body: runbook, vm, proposal_id, approved_by, and optionally vmid (the alert's; the vm must still be that guest).
Bearer PERIMETER_RUNBOOK_TOKEN (the bot's own, not its read-only MCP token). Perimeter re-checks
everything that matters itself (helpers.runbooks): approver ID, runbook allowlist, target host,
exclusions, one run at a time, cooldown, daily cap, a proposal runs once. Then it queues
perimeter.run_runbook; the bot polls GET /api/tasks/<id> for the result.
"""

from flask import Blueprint, jsonify, request

from config import cfg
from .alerts_bp import _authorized
from .audit import audit_log
from .shared import api_error

runbooks_bp = Blueprint("runbooks", __name__)


@runbooks_bp.route("/api/runbooks/run", methods=["POST"])
def api_runbooks_run():
    from helpers import runbooks

    if not cfg.RUNBOOK_TOKEN:
        return api_error("runbook token not configured", 503)
    if not _authorized(request, cfg.RUNBOOK_TOKEN):
        return api_error("unauthorized", 401)
    data = request.get_json(silent=True)
    fields = ("runbook", "vm", "proposal_id", "approved_by")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in fields) \
            or not data["runbook"] or not data["proposal_id"]:
        return api_error("runbook, vm, proposal_id and approved_by (strings) are required", 400)
    rb, vm, pid, who = (data[k] for k in fields)
    vmid = data.get("vmid") or ""
    if not isinstance(vmid, str):
        return api_error("vmid must be a string", 400)
    target = f"{rb}:{vm or '-'}"
    why = runbooks.refuse_reason(rb, vm, who, vmid)
    if why:
        audit_log("runbook_refused", target, f"discord:{who} proposal={pid}: {why}", user=f"discord:{who}")
        return api_error(why, 403)
    token, why = runbooks.reserve(rb, vm, pid)
    if not token:
        audit_log("runbook_refused", target, f"proposal={pid}: {why}", user=f"discord:{who}")
        return api_error(why, 409)
    import uuid
    from tasks.workflows import run_runbook
    task_id = str(uuid.uuid4())  # known before queuing, so the approval is always the trace's first line
    audit_log("runbook_approved", target, f"proposal={pid} task={task_id}" + (f" vmid={vmid}" if vmid else ""),
              user=f"discord:{who}")
    try:
        run_runbook.apply_async((rb, vm, pid, who, token), task_id=task_id)
    except Exception as e:  # broker down: give the lock back, say so in the trace
        runbooks.release(token)
        audit_log("runbook_result", target, f"failed proposal={pid}: not queued ({type(e).__name__})",
                  user=f"discord:{who}")
        return api_error(f"could not queue the job: {type(e).__name__}", 503)
    return jsonify({"task_id": task_id})
