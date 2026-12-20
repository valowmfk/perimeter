"""
The few Discord REST calls the bot needs (button clicks arrive over the Gateway, gateway.py).
Bot permissions: View Channel, Read Message History, Send Messages, Create Public Threads,
Send Messages in Threads. Nothing that edits or deletes other people's messages.
"""

from __future__ import annotations

import time

import httpx2

API = "https://discord.com/api/v10"
MAX_LEN = 2000  # Discord's per-message limit


class Discord:
    def __init__(self, bot_token: str, client: httpx2.Client | None = None):
        self._http = client or httpx2.Client(base_url=API, timeout=20, headers={
            "Authorization": f"Bot {bot_token}",
            "User-Agent": "DiscordBot (https://github.com/valowmfk/perimeter, 1.0)",
        })

    def _call(self, method: str, path: str, **kw) -> dict | list:
        for _ in range(3):
            r = self._http.request(method, path, **kw)
            if r.status_code == 429:  # rate limited: wait as told, then retry
                time.sleep(float(r.json().get("retry_after", 1)) + 0.1)
                continue
            r.raise_for_status()
            return r.json() if r.content else {}
        r.raise_for_status()
        return {}

    def find_alert_message(self, channel_id: str, fingerprints: set[str], limit: int = 50) -> str | None:
        """Newest message in the channel that carries one of these `fp:<fingerprint>` tags."""
        tags = {f"fp:{fp}" for fp in fingerprints}
        for msg in self._call("GET", f"/channels/{channel_id}/messages", params={"limit": limit}):
            text = msg.get("content", "")
            for e in msg.get("embeds", []):
                text += " ".join([e.get("title", ""), e.get("description", ""), (e.get("footer") or {}).get("text", "")]
                                 + [f.get("value", "") for f in e.get("fields", [])])
            if any(t in text for t in tags):
                return msg["id"]
        return None

    def post(self, channel_id: str, text: str) -> str:
        """Post text (split at Discord's limit); returns the first message's id."""
        first = None
        for i in range(0, max(len(text), 1), MAX_LEN):
            msg = self._call("POST", f"/channels/{channel_id}/messages",
                             json={"content": text[i:i + MAX_LEN], "allowed_mentions": {"parse": []}})
            first = first or msg["id"]
        return first

    def start_thread(self, channel_id: str, message_id: str, name: str) -> str:
        t = self._call("POST", f"/channels/{channel_id}/messages/{message_id}/threads",
                       json={"name": name[:100], "auto_archive_duration": 10080})
        return t["id"]

    def archive(self, thread_id: str) -> None:
        self._call("PATCH", f"/channels/{thread_id}", json={"archived": True})

    def post_buttons(self, channel_id: str, text: str, buttons: list[tuple[str, str, int]]) -> str:
        """One message with a row of buttons: (custom_id, label, style 1=primary 2=secondary 4=danger)."""
        row = {"type": 1, "components": [{"type": 2, "custom_id": c, "label": l, "style": s} for c, l, s in buttons]}
        msg = self._call("POST", f"/channels/{channel_id}/messages",
                         json={"content": text[:MAX_LEN], "components": [row], "allowed_mentions": {"parse": []}})
        return msg["id"]

    def answer(self, interaction: dict, kind: int, data: dict) -> None:
        """Interaction callback (within 3s of the click): 4 = reply, 7 = update the clicked message."""
        self._call("POST", f"/interactions/{interaction['id']}/{interaction['token']}/callback",
                   json={"type": kind, "data": {"allowed_mentions": {"parse": []}, **data}})
