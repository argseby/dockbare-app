"""The report to a Muffin client portal: what is in it, how it is signed, and what happens when it fails."""
import hashlib
import hmac
import json
import time

import pytest

from dockbare.muffin import FAILURES_BEFORE_EVENT
from tests.conftest import container
from tests.test_peers_remotes import uptime_app  # noqa: F401  (fixture)


@pytest.fixture
def muffin(uptime_app, monkeypatch):  # noqa: F811
    app, c, d = uptime_app
    core = app.extensions["dockbare"]
    monkeypatch.setattr(core.manager.notifier, "notify", lambda *a, **k: None)
    core.uptime.poll()
    sid = c.post("/api/uptime/services", json={"name": "Shop", "members": ["web", "db"]}).get_json()["id"]
    return core, c, d, f"service:{sid}"


def only(report):
    assert len(report["services"]) == 1
    return report["services"][0]


def test_state_of_a_service(muffin):
    core, c, d, key = muffin
    s = only(core.muffin.report())
    assert (s["key"], s["name"], s["status"], s["since"], s["last_backup"]) == (key, "Shop", "up", None, None)
    assert len(s["days"]) == 30 and s["days"][0] is None and s["days"][-1] == 100.0
    d.containers["db"].update({"state": "exited", "exit_code": 1})
    core.uptime.poll()
    core.uptime._failing_since["db"] -= 60
    core.uptime.poll()
    s = only(core.muffin.report())
    assert s["status"] == "down" and s["since"] <= time.time()


def test_partly_down(muffin):
    core, c, d, key = muffin
    c.put(f"/api/uptime/services/{key[8:]}", json={"name": "Shop", "members": ["web", "db"], "down_if_any": False})
    d.containers["db"].update({"state": "exited", "exit_code": 1})
    core.uptime.poll()
    core.uptime._failing_since["db"] -= 60
    core.uptime.poll()
    assert only(core.muffin.report())["status"] == "degraded"


def test_never_up_without_knowing(muffin):
    core, c, d, _ = muffin
    # stopped cleanly: no outage in Dockbare, but not online either
    for name in ("web", "db"):
        d.containers[name].update({"state": "exited", "exit_code": 0, "health": None})
    core.uptime.poll()
    assert core.uptime.incidents(open_only=True) == []
    assert only(core.muffin.report())["status"] == "unknown"
    # one that finished its work does not hide the other
    d.containers["web"].update({"state": "running"})
    core.uptime.poll()
    assert only(core.muffin.report())["status"] == "up"
    core.uptime.last_error = "Docker is gone"
    assert only(core.muffin.report())["status"] == "unknown"


def test_availability_counts_from_the_first_day(muffin):
    core, c, d, _ = muffin
    now = time.time()
    core.db.execute("UPDATE container_seen SET first_seen=?", (now - 10 * 86400,))
    core.db.execute("INSERT INTO incidents(container, kind, started_at, ended_at) VALUES('web', 'down', ?, ?)", (now - 5 * 86400, now - 4 * 86400))
    s = only(core.muffin.report(now))
    assert s["uptime"] == pytest.approx(90.0, abs=0.01)
    assert sum(d is not None for d in s["days"]) == 11


def test_checks_outside_of_services(muffin, monkeypatch):
    core, c, d, key = muffin
    monkeypatch.setattr(type(core.uptime), "_probe", lambda *a, **k: {"ok": True}, raising=False)
    chk = c.post("/api/uptime/checks", json={"name": "Café", "url": "https://cafe.example"}).get_json()
    keys = {s["key"]: s for s in core.muffin.report()["services"]}
    assert set(keys) == {key, f"check:{chk['id']}"}
    c.put(f"/api/uptime/services/{key[8:]}", json={"name": "Shop", "members": ["web", f"check:{chk['id']}"]})
    assert {s["key"] for s in core.muffin.report()["services"]} == {key}


def test_last_backup_is_the_oldest_of_all_volumes(muffin, monkeypatch):
    core, c, d, _ = muffin
    d.base.containers = [container("web", volumes=["files", "cache"]), container("db", volumes=["data"])]
    monkeypatch.setattr(core.manager, "list_backups", lambda volume=None: [
        {"volume": "files", "created_at": 500.0}, {"volume": "files", "created_at": 900.0},
        {"volume": "data", "created_at": 700.0}, {"volume": "other", "created_at": 1.0}])
    assert only(core.muffin.report())["last_backup"] == 700.0


def test_maintenance(muffin):
    core, c, d, key = muffin
    now = time.time()
    add = lambda **k: c.post("/api/uptime/announcements", json={"type": "maintenance", "title": "Update", "starts_at": now + 3600, "ends_at": now + 7200, **k}).get_json()["id"]  # noqa: E731
    one = add(services=["db"], message="Kurz weg")
    everything = add(services=[])
    add(services=["elsewhere"])
    add(services=["db"], public=False)
    old = add(services=["db"])
    core.db.execute("UPDATE announcements SET starts_at=?, ends_at=? WHERE id=?", (now - 9 * 86400, now - 8 * 86400, old))
    c.post("/api/uptime/announcements", json={"type": "incident", "title": "Störung", "services": ["db"]})
    windows = {w["id"]: w for w in core.muffin.report()["maintenance"]}
    assert set(windows) == {one, everything}
    assert windows[one] == {"id": one, "title": "Update", "message": "Kurz weg", "status": "scheduled",
                            "starts_at": pytest.approx(now + 3600), "ends_at": pytest.approx(now + 7200), "services": [key]}


class Answer:
    def __init__(self, status):
        self.status_code = status


def test_signed_and_only_with_both_settings(muffin, monkeypatch):
    core, c, d, _ = muffin
    sent = []
    monkeypatch.setattr("dockbare.muffin.requests.post", lambda url, **k: sent.append((url, k)) or Answer(200))
    assert core.muffin.send() is False and not sent
    core.muffin.url, core.muffin.secret = "https://muffin.example/dockbare", "s3cret"
    assert core.muffin.send() is True
    url, k = sent[0]
    stamp, signature = (part.split("=", 1)[1] for part in k["headers"]["X-Dockbare-Signature"].split(","))
    assert signature == hmac.new(b"s3cret", stamp.encode() + b"." + k["data"], hashlib.sha256).hexdigest()
    assert "s3cret" not in str(sent) and k["allow_redirects"] is False
    first = json.loads(k["data"])["instance"]
    c.put("/api/settings/general", json={"instance_name": "renamed"})
    assert core.muffin.report()["instance"] == first


def test_failures_are_logged_once(muffin, monkeypatch):
    core, c, d, _ = muffin
    core.muffin.url, core.muffin.secret = "https://muffin.example/dockbare", "s3cret"
    answer = Answer(500)
    monkeypatch.setattr("dockbare.muffin.requests.post", lambda *a, **k: answer)
    kinds = lambda: [e["kind"] for e in core.manager.list_events(kind="muffin.")]  # noqa: E731
    for _ in range(FAILURES_BEFORE_EVENT + 3):
        assert core.muffin.send() is False
    assert kinds() == ["muffin.failed"]
    answer.status_code = 200
    assert core.muffin.send() is True
    assert kinds() == ["muffin.recovered", "muffin.failed"]
