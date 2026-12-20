"""OBS-13 buttons: what gets offered, who may click, stale/replayed clicks, and the run's result in the thread."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from perimeter_bot import main as m  # noqa: E402
from perimeter_bot import runbooks as rbm  # noqa: E402
from perimeter_bot.triage import Triage  # noqa: E402

MATT = "111"


def alert(fp, vm="pkdev", rb="restart-agent", status="firing", vmid="417"):
    return {"fingerprint": fp, "status": status, "annotations": {"runbook": rb} if rb else {},
            "labels": {"alertname": "HostAgentDown", "severity": "warning", "vm": vm, "vmid": vmid}}


def group(*alerts):
    return {"groupKey": "gk1", "status": "firing", "commonLabels": {}, "alerts": list(alerts)}


class FakeDiscord:
    def __init__(self):
        self.posts, self.buttons, self.answers = [], [], []

    def find_alert_message(self, channel, fps):
        return "am-msg"

    def start_thread(self, channel, msg, name):
        return "thread1"

    def archive(self, thread):
        pass

    def post(self, channel, text):
        self.posts.append(text)
        return "m"

    def post_buttons(self, channel, text, buttons):
        self.buttons.append((text, [b[0] for b in buttons]))
        return "b"

    def answer(self, d, kind, data):
        self.answers.append((kind, data))


class FakePerimeter:
    def __init__(self, status=200, result=None):
        self.status, self.result, self.sent = status, result or {"ok": True, "detail": "alloy restarted"}, []

    def post(self, path, json):
        self.sent.append(json)
        body = {"task_id": "t1"} if self.status == 200 else {"error": "cooling down"}
        return type("R", (), {"status_code": self.status, "json": lambda s: body})()

    def get(self, path):
        return type("R", (), {"json": lambda s: {"state": "SUCCESS", "result": self.result}})()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(rbm.time, "sleep", lambda s: None)
    d, per = FakeDiscord(), FakePerimeter()
    store = m.Store(tmp_path / "bot.db")
    rbs = rbm.Runbooks(tmp_path / "bot.db", d, MATT, per)
    bot = m.Bot(d, store, {"warning": "w", "critical": "c"}, lambda *a: Triage("ok", []), rbs)
    return bot, rbs, d, per


def click(rbs, d, verb="run", user=MATT, now=None):
    pid = d.buttons[-1][1][0].split(":")[2]
    rbs.on_click({"type": 3, "id": "i", "token": "t", "data": {"custom_id": f"rb:{verb}:{pid}"},
                  "member": {"user": {"id": user}}}, now=now)
    return pid


def test_wanted_only_known_annotated_firing_and_not_an_outage():
    assert rbm.wanted([alert("f1"), alert("f2", rb=None), alert("f3", rb="rm-rf"), alert("f4", status="resolved")]) \
        == [("restart-agent", "pkdev", "417", "f1")]
    assert rbm.wanted([alert(f"f{i}", vm=f"vm{i}") for i in range(4)]) == []  # > MAX_VMS hosts
    assert rbm.wanted([alert("f1", vm="a", rb="rerun-drift-check"), alert("f2", vm="b", rb="rerun-drift-check")]) \
        == [("rerun-drift-check", "", "", "f1")]  # not per host: one button, no vmid


def test_offer_once_then_run_posts_result(setup):
    bot, rbs, d, per = setup
    bot.handle(group(alert("f1")))
    bot.handle(group(alert("f1")))  # Alertmanager repeat: no second button while one is pending
    assert len(d.buttons) == 1 and "restart Alloy on `pkdev`" in d.buttons[0][0]
    pid = click(rbs, d)
    assert per.sent == [{"runbook": "restart-agent", "vm": "pkdev", "vmid": "417", "proposal_id": pid, "approved_by": MATT}]
    assert d.answers[0][0] == 7 and d.answers[0][1]["components"] == []  # buttons removed
    assert d.posts[-1].startswith("✅ `restart-agent` on `pkdev`: alloy restarted")
    bot.handle(group(alert("f1")))  # succeeded: never offered again in this incident
    assert len(d.buttons) == 1


def test_only_matt_and_one_click(setup):
    bot, rbs, d, per = setup
    bot.handle(group(alert("f1")))
    click(rbs, d, user="999")
    assert d.answers[-1] == (4, {"content": "Only Matt can approve runbooks.", "flags": 64}) and not per.sent
    click(rbs, d)
    click(rbs, d)  # replay / double click
    assert len(per.sent) == 1 and "Already handled" in d.answers[-1][1]["content"]


def test_expired_and_resolved_buttons_do_nothing(setup):
    bot, rbs, d, per = setup
    bot.handle(group(alert("f1"), alert("f2", vm="kasm")))
    import time
    click(rbs, d, now=time.time() + rbm.EXPIRY)
    assert "expired" in d.answers[-1][1]["content"]
    bot.handle(group(alert("f1", status="resolved"), alert("f2")))
    pid_f1 = [b for b in d.buttons if "pkdev" in b[0]][0][1][0].split(":")[2]
    rbs.on_click({"type": 3, "id": "i", "token": "t", "data": {"custom_id": f"rb:run:{pid_f1}"},
                  "member": {"user": {"id": MATT}}})
    assert "already resolved" in d.answers[-1][1]["content"] and not per.sent


def test_dismiss_is_final(setup):
    bot, rbs, d, per = setup
    bot.handle(group(alert("f1")))
    click(rbs, d, verb="no")
    bot.handle(group(alert("f1")))
    assert not per.sent and len(d.buttons) == 1 and "dismissed" in d.answers[-1][1]["content"]


def test_refused_by_perimeter_is_shown(setup):
    bot, rbs, d, per = setup
    per.status = 409
    bot.handle(group(alert("f1")))
    click(rbs, d)
    assert d.posts[-1] == "⛔ Perimeter refused `restart-agent` on `pkdev`: cooling down"


def test_second_failure_freezes_the_incident(setup):
    bot, rbs, d, per = setup
    per.result = {"ok": False, "detail": "not ready"}
    bot.handle(group(alert("f1")))
    click(rbs, d)
    bot.handle(group(alert("f1")))  # failed: offered again on the next repeat
    assert len(d.buttons) == 2
    click(rbs, d)
    assert "Second failed run" in d.posts[-1]
    bot.handle(group(alert("f1")))
    assert len(d.buttons) == 2  # frozen


def test_kill_switch_offers_nothing(setup):
    bot, rbs, d, _ = setup
    rbs.enabled = False
    bot.handle(group(alert("f1")))
    assert d.buttons == []



def test_old_proposals_table_gets_the_vmid_column(tmp_path):
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "old.db"))
    db.execute("CREATE TABLE proposals (id TEXT PRIMARY KEY, incident_id INTEGER NOT NULL, runbook TEXT NOT NULL, "
               "vm TEXT NOT NULL, fingerprint TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, "
               "thread_id TEXT NOT NULL, text TEXT NOT NULL)")
    db.execute("INSERT INTO proposals VALUES ('p0', 1, 'start-guest', 'x', 'f', 0, 'failed', 't', 'old')")
    db.commit()
    rbm.Runbooks(tmp_path / "old.db", FakeDiscord(), MATT, FakePerimeter())
    assert sqlite3.connect(str(tmp_path / "old.db")).execute("SELECT vmid, text FROM proposals").fetchall() == [("", "old")]
