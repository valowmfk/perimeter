"""
Fold Alertmanager webhook deliveries into incidents. Pure: no I/O, so it's easy to test.

One incident per groupKey while it's open. Alertmanager re-sends the whole group on every repeat
(4h warning / 1h critical), so a delivery only produces actions for what changed:

  triage    first firing alerts of a new incident      -> Claude triage, thread under the alert
  followup  a new fingerprint in an open incident      -> short triage in the same thread
  resolved  fingerprints that resolved                 -> a line in the thread
  closed    every seen fingerprint resolved            -> "resolved after Xh", archive the thread

A group that fires again after it closed is a new incident (new thread).
"""

from __future__ import annotations

from dataclasses import dataclass, field

SEVERITY_RANK = {"warning": 1, "critical": 2}


@dataclass
class Incident:
    group_key: str
    severity: str
    opened: float
    seen: set = field(default_factory=set)       # fingerprints that fired
    resolved: set = field(default_factory=set)   # fingerprints that resolved
    channel_id: str = ""
    thread_id: str = ""
    closed: bool = False


def _severity(alerts: list[dict]) -> str:
    return max((a.get("labels", {}).get("severity", "warning") for a in alerts),
               key=lambda s: SEVERITY_RANK.get(s, 0), default="warning")


def fold(incident: Incident | None, group: dict, now: float) -> tuple[Incident | None, list[tuple[str, list[dict]]]]:
    """(incident after this delivery, actions). `incident` is the open one for this groupKey, if any."""
    alerts = group.get("alerts", [])
    firing = [a for a in alerts if a.get("status") == "firing"]
    gone = [a for a in alerts if a.get("status") == "resolved"]

    if incident is None or incident.closed:
        if not firing:
            return incident, []  # a resolve for something we never saw open
        incident = Incident(group_key=group["groupKey"], severity=_severity(firing), opened=now,
                            seen={a["fingerprint"] for a in firing})
        return incident, [("triage", firing)]

    actions = []
    new = [a for a in firing if a["fingerprint"] not in incident.seen]
    if new:
        incident.seen |= {a["fingerprint"] for a in new}
        actions.append(("followup", new))
    newly_gone = [a for a in gone if a["fingerprint"] in incident.seen and a["fingerprint"] not in incident.resolved]
    if newly_gone:
        incident.resolved |= {a["fingerprint"] for a in newly_gone}
        actions.append(("resolved", newly_gone))
    # A fingerprint that fires again after resolving is open again
    incident.resolved -= {a["fingerprint"] for a in firing}
    if incident.seen <= incident.resolved:
        incident.closed = True
        actions.append(("closed", []))
    return incident, actions
