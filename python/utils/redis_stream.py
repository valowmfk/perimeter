"""Redis pub/sub to SSE streaming helper.

Subscribes to a Redis channel and yields Server-Sent Events for Flask responses.
Used by all streaming endpoints (VM provision, playbook, template refresh, etc.)
"""

import time

import redis
from config import cfg


def sse_subscribe(channel: str, timeout: int = 6 * 3600 + 900, keepalive: int = 15):
    """Subscribe to a Redis pub/sub channel and yield SSE events.

    Args:
        channel: Redis channel name (e.g., 'perimeter:task:<task_id>')
        timeout: Maximum time to listen in seconds (just over the 6 h node-update
            limit, the longest job; a made-up task id would otherwise hold the
            thread and a Redis connection forever)
        keepalive: seconds between SSE comment lines while idle. Browsers ignore
            them; writing one to a closed connection ends the generator, and they
            keep proxies from dropping a quiet stream.

    Yields:
        SSE-formatted strings: 'data: <line>\n\n' (and ': keepalive\n\n')
    """
    r = redis.Redis.from_url(cfg.REDIS_URL)
    pubsub = r.pubsub()
    pubsub.subscribe(channel)
    deadline = time.monotonic() + timeout

    try:
        while time.monotonic() < deadline:
            message = pubsub.get_message(ignore_subscribe_messages=True, timeout=keepalive)
            if message is None:
                yield ": keepalive\n\n"
                continue
            if message["type"] == "message":
                line = message["data"].decode("utf-8", errors="replace")
                yield f"data: {line}\n\n"
                if line == "__COMPLETE__":
                    break
    finally:
        pubsub.unsubscribe(channel)
        pubsub.close()
        r.close()


def get_task_channel(task_id: str) -> str:
    """Return the standard Redis channel name for a task."""
    return f"perimeter:task:{task_id}"
