"""
Perimeter's MCP endpoint (OBS-11): POST /mcp, MCP streamable HTTP with plain JSON replies.

Read-only tools (helpers.mcp_tools), plus the OBS-14 handoff tools for agent clients only
(helpers.handoffs.AGENTS: never discord-bot, whose model reads alert text). One bearer token per client, from
PERIMETER_MCP_TOKENS ("client:token,client:token" in SOPS); each call is logged with the client
name. The source allowlist still applies: loopback and the configured sources only.
No session state and no server-initiated stream, so GET/DELETE answer 405.
"""

from __future__ import annotations

import hmac
import json

from flask import Blueprint, Response, jsonify, request

from axapi.utils import qlog, qlog_warning
from config import cfg

mcp_bp = Blueprint("mcp", __name__)

COMPONENT = "MCP"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")  # newest first


def _client() -> str | None:
    """Name of the client whose token was presented, else None (constant-time per token)."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    given = header[7:].encode()
    match = None
    for entry in filter(None, (e.strip() for e in cfg.MCP_TOKENS.split(","))):
        name, _, token = entry.partition(":")
        if token and hmac.compare_digest(given, token.encode()):
            match = name
    return match


def _result(rid, result):
    return jsonify({"jsonrpc": "2.0", "id": rid, "result": result})


def _error(rid, code, message, status=200):
    return jsonify({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}), status


@mcp_bp.route("/mcp", methods=["GET", "DELETE"])
def mcp_no_stream():
    return Response(status=405, headers={"Allow": "POST"})


@mcp_bp.route("/mcp", methods=["POST"])
def mcp():
    from helpers.handoffs import AGENTS
    from helpers.mcp_tools import HANDOFF_TOOLS, NOT_A_COMMAND, TOOLS

    client = _client()
    if not client:
        return _error(None, -32001, "unauthorized", 401)
    msg = request.get_json(silent=True)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(None, -32600, "invalid request (single JSON-RPC 2.0 message expected)", 400)
    rid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if rid is None:  # a notification (e.g. notifications/initialized): nothing to answer
        return Response(status=202)

    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(rid, {
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "perimeter", "version": "1.0"},
            "instructions": "Read-only view of Perimeter (homelab automation): VMs, drift, schedules, certs, "
                            "job log. Metrics and alerts are in the grafana MCP server."
                            + (" Handoff tools: " + NOT_A_COMMAND if client in AGENTS else ""),
        })
    if method == "ping":
        return _result(rid, {})
    tools = {**TOOLS, **(HANDOFF_TOOLS if client in AGENTS else {})}
    if method == "tools/list":
        return _result(rid, {"tools": [{"name": n, "description": d, "inputSchema": s}
                                       for n, (_, d, s) in tools.items()]})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in tools or not isinstance(args, dict):
            return _error(rid, -32602, f"unknown tool {name!r}")
        fn, _, schema = tools[name]
        if name in HANDOFF_TOOLS:  # strict: an unknown field (e.g. a spoofed "from") refuses the call
            return _handoff_call(rid, client, name, fn, args, sorted(set(args) - set(schema["properties"])))
        args = {k: v for k, v in args.items() if k in schema["properties"]}
        qlog(COMPONENT, f"{client} called {name} {json.dumps(args)[:200]}")
        try:
            data = fn(**args)
        except Exception as exc:
            qlog_warning(COMPONENT, f"{client}: {name} failed: {exc}")
            return _result(rid, {"content": [{"type": "text", "text": f"{name} failed: {exc}"}], "isError": True})
        return _result(rid, {"content": [{"type": "text", "text": json.dumps(data, default=str)}],
                             "structuredContent": data, "isError": False})
    return _error(rid, -32601, f"method not found: {method}")


def _handoff_call(rid, client, name, fn, args, unknown=()):
    """Handoff tools: the agent comes from the token; post/ack and every refusal get an AUDIT line (no body)."""
    from helpers.handoffs import AGENTS, Refused
    from .audit import audit_log
    agent = AGENTS[client]
    qlog(COMPONENT, f"{client} called {name}" + (f" id={args.get('id')}" if name == "handoff_ack" else ""))
    try:
        if unknown:
            raise Refused(f"unknown arguments: {', '.join(unknown)[:200]}")
        data = fn(agent, **args)
    except Refused as exc:
        audit_log("handoff_refused", name, f"from={agent}: {exc}", user=agent)
        return _result(rid, {"content": [{"type": "text", "text": f"{name} refused: {exc}"}], "isError": True})
    except (TypeError, ValueError) as exc:  # missing/odd arguments
        return _result(rid, {"content": [{"type": "text", "text": f"{name} failed: {exc}"}], "isError": True})
    if name in ("handoff_post", "handoff_ack"):
        audit_log(name, f"handoff {data['id']}", f"from={data['from']} to={data['to']} topic={data['topic']}"
                  + (f" by={agent}" if name == "handoff_ack" else ""), user=agent)
    return _result(rid, {"content": [{"type": "text", "text": json.dumps(data, default=str)}],
                         "structuredContent": data, "isError": False})
