import os
import time

os.environ["SAUNA_NO_AUTOAPP"] = "1"

from fastapi.testclient import TestClient

from tests.test_app import H, login, make


def test_limits_135_190(monkeypatch):
    monkeypatch.setenv("SAUNA_MIN_TEMP_F", "104")
    monkeypatch.setenv("SAUNA_MAX_TEMP_F", "230")
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        for f, want_c in [(135, 58), (136, 58), (190, 87), (189, 87), (170, 77), (1000, 87), (-5, 58)]:
            c.post("/api/target", json={"temp_f": f}, headers=H)
            got = fake.sent[-1][1]
            assert got == want_c, (f, got)
            assert 135 <= got * 9 / 5 + 32 <= 190


def test_schedule_add_list_cancel_and_limits(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.get("/api/schedules").status_code == 401
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        ready = time.time() + 3 * 3600
        r = c.post("/api/schedules", json={"ready_at": ready, "target_f": 250}, headers=H)
        assert r.status_code == 200, r.text
        sid = r.json()["id"]
        d = c.get("/api/schedules").json()
        assert len(d["upcoming"]) == 1
        x = d["upcoming"][0]
        assert x["target_f"] == 189 and x["by"] == "Dad"
        assert x["start_at"] < x["ready_at"]
        assert c.post("/api/schedules", json={"ready_at": time.time() + 60, "target_f": 170}, headers=H).status_code == 400
        assert c.post(f"/api/schedules/{sid}/cancel", headers=H).status_code == 200
        assert c.get("/api/schedules").json()["upcoming"] == []
        assert fake.sent == []  # nothing sent to the sauna


def test_due_schedule_starts_sauna(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        store = app.state.sched_store
        from app.schedules import new_schedule
        import asyncio
        item = new_schedule(time.time() + 5 * 60, 171, "Aaron", "dev")  # from 158 F -> starts soon
        asyncio.run(store.put(item))
        res = asyncio.run(app.state.run_due_schedules())
        assert res["started"] == 1
        assert fake.on is True
        assert ("target", 77) in fake.sent
        assert store.items[item["id"]]["status"] == "started"
        # running again does nothing
        asyncio.run(app.state.run_due_schedules())
        assert fake.sent.count(("active", True)) == 1


def test_future_schedule_waits(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        import asyncio
        from app.schedules import new_schedule
        asyncio.run(app.state.sched_store.put(new_schedule(time.time() + 6 * 3600, 171, "Aaron", "d")))
        asyncio.run(app.state.run_due_schedules())
        assert fake.on is False and fake.sent == []


def test_tick_secret(monkeypatch):
    monkeypatch.setenv("SAUNA_TICK_SECRET", "s3cret")
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.get("/api/tick").status_code == 403
        assert c.get("/api/tick", headers={"Authorization": "Bearer nope"}).status_code == 403
        assert c.get("/api/tick", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_tick_disabled_without_secret(monkeypatch):
    monkeypatch.delenv("SAUNA_TICK_SECRET", raising=False)
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.get("/api/tick").status_code == 404


def test_brother_not_offered(monkeypatch):
    monkeypatch.setenv("SAUNA_NAMES", "Aaron,Dad,Brother")
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        names = c.get("/api/me").json()["names"]
        assert "Brother" not in names and "Aaron" in names
