"""
Minimal Discord Gateway client (OBS-13): only to receive button clicks (INTERACTION_CREATE).
Outbound websocket, so no public interactions endpoint. intents=0: interactions need none.

shortcut: reconnects with a fresh IDENTIFY instead of RESUME, so a click made during the few
seconds of a reconnect is lost (Discord shows "interaction failed"; Matt clicks again). Add RESUME
if that happens often.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading

from websockets.asyncio.client import connect

URL = "wss://gateway.discord.gg/?v=10&encoding=json"
log = logging.getLogger("perimeter-discord")


async def _session(token: str, on_interaction) -> None:
    async with connect(URL, max_size=2 ** 22) as ws:
        hello = json.loads(await ws.recv())
        interval = hello["d"]["heartbeat_interval"] / 1000
        state = {"seq": None, "acked": True}

        async def beat():
            while True:
                await asyncio.sleep(interval)
                if not state["acked"]:  # zombie connection: drop it and reconnect
                    await ws.close(4000)
                    return
                state["acked"] = False
                await ws.send(json.dumps({"op": 1, "d": state["seq"]}))

        hb = asyncio.create_task(beat())
        try:
            await ws.send(json.dumps({"op": 2, "d": {"token": token, "intents": 0, "properties": {
                "os": "linux", "browser": "perimeter-discord", "device": "perimeter-discord"}}}))
            async for raw in ws:
                m = json.loads(raw)
                if m.get("s") is not None:
                    state["seq"] = m["s"]
                op = m.get("op")
                if op == 11:
                    state["acked"] = True
                elif op == 1:
                    await ws.send(json.dumps({"op": 1, "d": state["seq"]}))
                elif op in (7, 9):  # reconnect / invalid session
                    return
                elif op == 0 and m.get("t") == "READY":
                    log.info("gateway ready")
                elif op == 0 and m.get("t") == "INTERACTION_CREATE":
                    # Its own thread: the handler blocks (REST, then polling a job) and must not stall heartbeats
                    threading.Thread(target=on_interaction, args=(m["d"],), daemon=True).start()
        finally:
            hb.cancel()


async def run(token: str, on_interaction) -> None:
    while True:
        try:
            await _session(token, on_interaction)
        except Exception as exc:  # network, close codes: log and reconnect
            log.warning("gateway disconnected (%s: %s); reconnecting", type(exc).__name__, exc)
        await asyncio.sleep(5)


def start(token: str, on_interaction) -> threading.Thread:
    t = threading.Thread(target=lambda: asyncio.run(run(token, on_interaction)), name="gateway", daemon=True)
    t.start()
    return t
