"""perimeter-discord: incident folding, and the handle() flow with Discord and triage faked."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from perimeter_bot import main as m  # noqa: E402
from perimeter_bot.incidents import fold  # noqa: E402
from perimeter_bot.triage import Triage  # noqa: E402


def a(fp, status="firing", sev="warning", vm="pkdev"):
    return {"fingerprint": fp, "status": status, "labels": {"alertname": "HostLowDisk", "severity": sev, "vm": vm}}


def g(*alerts, status="firing"):
    return {"groupKey": "gk1", "status": status, "commonLabels": {}, "alerts": list(alerts)}


# ── folding ──────────────────────────────────────────────────

def test_new_group_triages_and_repeats_are_silent():
    inc, acts = fold(None, g(a("f1")), 0)
    assert [k for k, _ in acts] == ["triage"] and inc.seen == {"f1"} and inc.severity == "warning"
    inc, acts = fold(inc, g(a("f1")), 10)  # Alertmanager's repeat
    assert acts == []


def test_new_fingerprint_is_a_followup_and_full_resolve_closes():
    inc, _ = fold(None, g(a("f1")), 0)
    inc, acts = fold(inc, g(a("f1"), a("f2", vm="kasm")), 1)
    assert [(k, [x["fingerprint"] for x in al]) for k, al in acts] == [("followup", ["f2"])]
    inc, acts = fold(inc, g(a("f1", "resolved"), a("f2")), 2)
    assert [k for k, _ in acts] == ["resolved"] and not inc.closed
    inc, acts = fold(inc, g(a("f1", "resolved"), a("f2", "resolved"), status="resolved"), 3)
    assert [k for k, _ in acts] == ["resolved", "closed"] and inc.closed


def test_refire_after_close_is_a_new_incident_and_stray_resolve_is_ignored():
    assert fold(None, g(a("f1", "resolved"), status="resolved"), 0) == (None, [])
    inc, _ = fold(None, g(a("f1")), 0)
    inc, _ = fold(inc, g(a("f1", "resolved"), status="resolved"), 1)
    inc2, acts = fold(inc, g(a("f1")), 2)
    assert inc2 is not inc and [k for k, _ in acts] == ["triage"]


def test_critical_anywhere_makes_it_critical():
    inc, _ = fold(None, g(a("f1"), a("f2", sev="critical")), 0)
    assert inc.severity == "critical"


# ── handle() ─────────────────────────────────────────────────

class FakeDiscord:
    def __init__(self, has_alert_msg=True):
        self.has, self.posts, self.threads, self.archived = has_alert_msg, [], [], []

    def find_alert_message(self, channel, fps):
        return "am-msg" if self.has else None

    def post(self, channel, text):
        self.posts.append((channel, text))
        return f"msg{len(self.posts)}"

    def start_thread(self, channel, msg, name):
        self.threads.append((channel, msg, name))
        return "thread1"

    def archive(self, thread):
        self.archived.append(thread)


def bot(tmp_path, discord, triage_fn=None):
    calls = []

    def fake_triage(alerts, group, followup):
        calls.append(([x["fingerprint"] for x in alerts], followup))
        return Triage("**What's wrong** disk", ["query_prometheus({})"])
    b = m.Bot(discord, m.Store(tmp_path / "bot.db"), {"warning": "ch-warn", "critical": "ch-crit"}, triage_fn or fake_triage)
    return b, calls


def test_threads_under_alertmanagers_message_and_survives_restart(tmp_path):
    d = FakeDiscord()
    b, calls = bot(tmp_path, d)
    b.handle(g(a("f1")))
    assert d.threads == [("ch-warn", "am-msg", "triage: HostLowDisk pkdev")]
    assert d.posts[-1][0] == "thread1" and "1 read-only tool calls" in d.posts[-1][1] and calls == [(["f1"], False)]
    b2, calls2 = bot(tmp_path, d)  # new process, same db: the repeat is still recognised
    b2.handle(g(a("f1")))
    assert calls2 == [] and len(d.threads) == 1
    b2.handle(g(a("f1", "resolved"), status="resolved"))
    assert "resolved" in d.posts[-2][1] and d.posts[-1][1].startswith("All clear") and d.archived == ["thread1"]


def test_falls_back_to_own_message_with_fp_tags(tmp_path, monkeypatch):
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    d = FakeDiscord(has_alert_msg=False)
    b, _ = bot(tmp_path, d)
    b.handle(g(a("f1", sev="critical")))
    assert d.posts[0][0] == "ch-crit" and "fp:f1" in d.posts[0][1] and d.threads[0][1] == "msg1"


def test_failed_triage_still_keeps_the_incident(tmp_path):
    d = FakeDiscord()

    def boom(*_):
        raise RuntimeError("api down")
    b, _ = bot(tmp_path, d, boom)
    b.handle(g(a("f1")))
    assert "Triage failed (RuntimeError)" in d.posts[-1][1]
    assert b.store.open_incident("gk1")[1].thread_id == "thread1"
