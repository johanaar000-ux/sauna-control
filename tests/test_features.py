"""Family features: history, persistence, schedules, notices, learned heat-up."""
import asyncio
import json
import time

from fastapi.testclient import TestClient

from app import main
from app.heat import heatup_minutes
from app.learn import blend_heatup
from app.persist import merge_by_id, sanitize_schedule
from app.schedules import new_schedule, roll_weekly
from tests.test_app import FakeSauna, H, _fast_sleep, login, make


def test_blend_trusts_three_real_sessions():
    samples = [
        {"start_f": 70, "target_f": 171, "minutes": 30},
        {"start_f": 80, "target_f": 180, "minutes": 30},
        {"start_f": 70, "target_f": 171, "minutes": 30},
    ]
    # No history: the old hour-from-70 rule.
    assert blend_heatup(70, 171, [], heatup_minutes(70, 171)) == 60
    # Three similar sessions at 30 minutes: use that.
    assert blend_heatup(70, 171, samples, 60) == 30
    # One session only nudges.
    mid = blend_heatup(70, 171, samples[:1], 60)
    assert 45 < mid < 55


def test_merge_keeps_newer_cancel():
    future = time.time() + 3600
    server = [{"id": "abc123", "ready_at": future, "target_f": 170, "status": "cancelled", "updated_at": 50}]
    client = [{"id": "abc123", "ready_at": future, "target_f": 170, "status": "pending", "updated_at": 10}]
    merged = merge_by_id(server, client, 10)
    assert merged[0]["status"] == "cancelled"
    # A phone that was asleep can still restore a schedule the server lost.
    restored = merge_by_id([], [sanitize_schedule({
        "id": "def456", "ready_at": future, "target_f": 176, "status": "pending", "updated_at": 3,
        "created_by": "Dad",
    })], 10)
    assert restored[0]["id"] == "def456" and restored[0]["created_by"] == "Dad"


def test_who_and_when_it_turns_off(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.current = 21.0
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        d = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()
        assert d["by"] == "Dad"
        assert d["on"] is True and d["hot"] is False
        assert abs(d["off_at"] - (time.time() + 3600)) < 30
        assert d["session_id"]
        assert d["progress"] is not None and d["progress"] < 0.05
        sessions = c.get("/api/sessions").json()["sessions"]
        assert sessions[0]["by"] == "Dad"
        assert sessions[0]["target_f"] == 171
        assert sessions[0]["at"] > time.time() - 60


def test_favorite_is_per_person(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as dad, TestClient(app) as aaron:
        login(dad)
        login(aaron)
        dad.post("/api/name", json={"name": "Dad"}, headers=H)
        aaron.post("/api/name", json={"name": "Aaron"}, headers=H)
        r = dad.post("/api/favorite", json={"temp_f": 250}, headers=H)
        assert r.status_code == 200
        assert r.json()["favorite_f"] == 189  # wheel cap
        assert dad.get("/api/status").json()["favorite_f"] == 189
        assert aaron.get("/api/status").json()["favorite_f"] is None
        assert dad.post("/api/favorite", json={"temp_f": None}, headers=H).json()["favorite_f"] is None


def test_learned_heat_changes_hot_by(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.current = 21.0
    for i in range(3):
        app.state.blob.doc["heat"].append(
            {"id": str(i), "start_f": 70, "target_f": 171, "minutes": 30, "at": 1, "updated_at": 1}
        )
    with TestClient(app) as c:
        login(c)
        d = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()
        assert abs(d["hot_by"] - (time.time() + 30 * 60)) < 45
        assert d["heat_samples"] == 3


def test_edit_and_weekly_schedule(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        ready = time.time() + 4 * 3600
        sid = c.post("/api/schedules", json={"ready_at": ready, "target_f": 170}, headers=H).json()["id"]
        later = time.time() + 5 * 3600
        r = c.post(f"/api/schedules/{sid}/edit", json={"ready_at": later, "target_f": 160, "repeat": "weekly"}, headers=H)
        assert r.status_code == 200, r.text
        x = c.get("/api/schedules").json()["upcoming"][0]
        assert x["id"] == sid and x["repeat"] == "weekly" and x["target_f"] == 160
        assert abs(x["ready_at"] - later) < 5
        # Turning a weekly one loose: it comes back next week instead of disappearing.
        import app.schedules as schedules
        item = asyncio.run(app.state.sched_store.get(sid))
        before = item["ready_at"]
        roll_weekly(item, "America/Los_Angeles", time.time())
        assert item["status"] == "pending"
        assert item["ready_at"] > before + 5 * 86400
        assert schedules.next_weekly_ts(item["weekday"], item["hour"], item["minute"], "America/Los_Angeles", time.time())


def test_weekly_schedule_starts_and_rolls(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.current = 70.0  # already warm, so it is due to start now
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Aaron"}, headers=H)
        ready = time.time() + 6 * 60
        assert c.post("/api/schedules", json={"ready_at": ready, "target_f": 171, "repeat": "weekly"}, headers=H).status_code == 200
        res = asyncio.run(app.state.run_due_schedules())
        assert res["started"] == 1 and fake.on is True
        upcoming = c.get("/api/schedules").json()["upcoming"]
        assert len(upcoming) == 1
        assert upcoming[0]["repeat"] == "weekly"
        assert upcoming[0]["ready_at"] > time.time() + 5 * 86400
        assert c.get("/api/sessions").json()["sessions"][0]["by"] == "Aaron"


def test_missed_schedule_is_a_clear_alert(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        item = new_schedule(time.time() - 3 * 3600, 171, "Dad", "dev")
        asyncio.run(app.state.sched_store.put(item))
        asyncio.run(app.state.run_due_schedules())
        recent = c.get("/api/schedules").json()["recent"]
        assert recent and recent[0]["alert"] == "missed"
        assert "late" in recent[0]["alert_note"].lower() or recent[0]["alert_note"]
        assert c.post(f"/api/schedules/{item['id']}/ack", headers=H).status_code == 200
        assert c.get("/api/schedules").json()["recent"][0]["alert"] == ""


def test_hot_push_and_session_notices(monkeypatch):
    monkeypatch.setenv("SAUNA_GIFT_REVEAL", "2099-01-01T00:00:00-08:00")
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    app, fake, store = make(monkeypatch)
    sent = []

    import pywebpush

    def fake_webpush(subscription_info, data, **kw):
        sent.append((subscription_info["endpoint"], json.loads(data)["body"]))

    monkeypatch.setattr(pywebpush, "webpush", fake_webpush)
    store.items["https://push.example/aaron"] = {
        "endpoint": "https://push.example/aaron", "keys": {"p256dh": "x", "auth": "y"},
        "_name": "Aaron", "_device": "dev-aaron",
    }
    store.items["https://push.example/dad"] = {
        "endpoint": "https://push.example/dad", "keys": {"p256dh": "x", "auth": "y"},
        "_name": "Dad", "_device": "dev-dad",
    }
    with TestClient(app) as aaron:
        login(aaron)
        aaron.post("/api/name", json={"name": "Aaron"}, headers=H)
        # The sender's device id is in the cookie, not "dev-aaron". Subscribe this phone
        # so the "other phones" check is the dad endpoint we can see.
        aaron.post("/api/push/subscribe", headers=H, json={
            "subscription": {"endpoint": "https://push.example/phone", "keys": {"p256dh": "x", "auth": "y"}}
        })
        aaron.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        time.sleep(0.3)
        sent.clear()  # drop the "taking steam" notice
        fake.current = 80
        app.state.sauna["cache"] = None
        assert aaron.get("/api/status").json()["hot"] is True
        time.sleep(0.4)
        hot = [(e, b) for e, b in sent if b == "Sauna's hot"]
        assert hot, sent
        assert all(e != "https://push.example/phone" for e, _ in hot)
        # Before Christmas the new "it's hot" notice stays with Aaron.
        assert any(e == "https://push.example/aaron" for e, _ in hot)
        assert all(e != "https://push.example/dad" for e, _ in hot)

        # 10 minutes before it turns itself off.
        sent.clear()
        fake.current = 60
        fake.remaining = 10
        app.state.sauna["hot_sent"] = True
        app.state.sauna["was_hot"] = False
        app.state.sauna["cache"] = None
        asyncio.run(app.state.run_notices())
        assert any("10 minutes" in b for _, b in sent)
        n = len(sent)
        asyncio.run(app.state.run_notices())
        assert len(sent) == n

        # Heating a long time and barely warmer.
        sent.clear()
        fake.current = 22
        fake.target = 77
        fake.on_time = 90
        fake.remaining = 5
        app.state.sauna["session_start_f"] = 70
        app.state.sauna["stall_sent"] = False
        app.state.sauna["ending_sent"] = True
        app.state.sauna["cache"] = None
        asyncio.run(app.state.run_notices())
        assert any("isn't getting hot" in b for _, b in sent)


def test_cold_plunge_after_a_real_session(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        c.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        # A tap on and right back off is not a cold plunge.
        quick = c.post("/api/power", json={"on": False}, headers=H).json()
        assert quick["on"] is False and quick["cold"] is None
        c.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        app.state.sauna["seen_on_since"] = time.time() - 600
        done = c.post("/api/power", json={"on": False}, headers=H).json()
        assert done["cold"]["by"] == "Dad"
        assert c.post("/api/cold/dismiss", headers=H).status_code == 200
        assert c.get("/api/status").json()["cold"] is None


def test_vault_restores_and_does_not_resurrect_a_cancel(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        ready = time.time() + 5 * 3600
        sid = c.post("/api/schedules", json={"ready_at": ready, "target_f": 170}, headers=H).json()["id"]
        saved = dict(app.state.sched_store.items[sid])
        saved["updated_at"] = 1
        saved["status"] = "pending"
        assert c.post(f"/api/schedules/{sid}/cancel", headers=H).status_code == 200
        c.post("/api/vault", json={"vault": {"schedules": [saved], "sessions": [{
            "id": "sess1", "by": "Dad", "at": time.time() - 100, "target_f": 176, "updated_at": time.time(),
        }]}}, headers=H)
        body = c.get("/api/schedules").json()
        assert body["upcoming"] == []
        assert c.get("/api/sessions").json()["sessions"][0]["by"] == "Dad"
        vault = c.get("/api/vault").json()["vault"]
        assert "push" not in vault
        # An empty copy from another phone must not wipe what the server has.
        assert c.post("/api/vault", json={"vault": {}}, headers=H).status_code == 200
        assert c.get("/api/sessions").json()["sessions"]


def test_file_survives_a_new_process(monkeypatch, tmp_path):
    monkeypatch.setenv("SAUNA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SAUNA_PIN", "2468")
    monkeypatch.setenv("SAUNA_USERS", "")
    monkeypatch.setenv("SAUNA_MOCK", "0")
    monkeypatch.setenv("HARVIA_USER", "u")
    monkeypatch.setenv("HARVIA_PASS", "p")
    monkeypatch.setattr(main.asyncio, "sleep", _fast_sleep)
    app1 = main.create_app(client=FakeSauna(), settings=main.Settings())
    with TestClient(app1) as c:
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        assert c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()["by"] == "Dad"
        ready = time.time() + 3 * 3600
        assert c.post("/api/schedules", json={"ready_at": ready, "target_f": 170}, headers=H).status_code == 200
        assert c.post("/api/push/subscribe", headers=H, json={
            "subscription": {"endpoint": "https://push.example/dad", "keys": {"p256dh": "x", "auth": "y"}}
        }).status_code == 200
    app2 = main.create_app(client=FakeSauna(), settings=main.Settings())
    with TestClient(app2) as c:
        login(c)
        sched = c.get("/api/schedules").json()
        assert sched["storage"] == "file" and len(sched["upcoming"]) == 1
        assert c.get("/api/sessions").json()["sessions"][0]["by"] == "Dad"
        subs = asyncio.run(app2.state.store.all())
        assert {s["endpoint"] for s in subs} == {"https://push.example/dad"}


def test_shell_cache_and_screens_exist():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "app/static/index.html").read_text()
    js = (root / "app/static/app.js").read_text()
    sw = (root / "app/static/sw.js").read_text()
    css = (root / "app/static/style.css").read_text()
    assert 'id="panelWho"' in html and "Who turned it on" in html
    assert "Updating..." in html and "Updating..." in js
    assert 'id="hotMoment"' in html and "It's hot!" in html
    assert "Cold plunge time" in html
    assert "turned it on" in js and "turns off about" in js
    assert "prefers-reduced-motion" in js or "prefersStill" in js
    assert "sauna-shell" in sw and "caches.delete" in sw and "push" in sw
    assert "prefers-reduced-motion" in css
    assert "-webkit-appearance: none" in css and "appearance: none" in css
    assert "Brother" not in html
