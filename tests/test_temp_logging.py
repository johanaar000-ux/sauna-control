"""Once-a-minute private temperature logging."""
import asyncio
import json
import time

from fastapi.testclient import TestClient

from app import main
from tests.test_app import FakeSauna, H, _fast_sleep, login, make


def _temps(out: str) -> list[dict]:
    rows = []
    for line in out.splitlines():
        if line.startswith("SAUNA_TEMP "):
            rows.append(json.loads(line.split(" ", 1)[1]))
    return rows


def _visits(out: str) -> list[dict]:
    rows = []
    for line in out.splitlines():
        if line.startswith("SAUNA_VISIT "):
            rows.append(json.loads(line.split(" ", 1)[1]))
    return rows


def _summaries(out: str) -> list[dict]:
    return [v for v in _visits(out) if v.get("kind") == "summary"]


def test_heater_already_on_after_restart_starts_logging(monkeypatch, capsys):
    """Last night the process woke with the heater already on and no session id.
    The loop kept reading Harvia, but note_reading returned without a log line.
    """
    app, fake, _ = make(monkeypatch)
    fake.on = True
    fake.current = 83.0  # 181 F
    fake.target = 82     # 180 F
    fake.remaining = 20
    with TestClient(app) as c:
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        temps = _temps(out)
        assert temps, "heater already on after restart must still log a reading"
        assert temps[0]["f"] == 181 and temps[0]["on"] is True
        assert temps[0]["sid"]
        login(c)
        assert c.get("/api/status").json()["session_id"] == temps[0]["sid"]


def test_vault_restore_keeps_session_and_turn_off_writes_summary(monkeypatch, capsys):
    """Phone vault can put the active session back after a wiped disk.
    Turn-off must still write the final reading and one summary.
    """
    app, fake, _ = make(monkeypatch)
    fake.on = True
    fake.current = 83.0
    fake.target = 82
    started = time.time() - 20 * 60
    active = {
        "id": "2a28d00f",
        "by": "Dad",
        "at": started,
        "target_f": 180,
        "start_f": 120,
        "dev": "",
        "updated_at": time.time(),
    }
    with TestClient(app) as c:
        # Loop sees the heater first, while the disk is still empty.
        asyncio.run(app.state.run_notices())
        started_out = capsys.readouterr().out
        live = _temps(started_out)
        assert live and live[0]["on"] is True
        sid = live[0]["sid"]
        login(c)
        c.post("/api/vault", json={"vault": {"active": active, "sessions": [{
            "id": "2a28d00f", "by": "Dad", "at": started, "target_f": 180,
            "start_f": 120, "updated_at": time.time(),
        }]}}, headers=H)
        app.state.sauna["cache"] = None
        app.state.sauna["last_temp_at"] = time.time() - 60
        assert c.get("/api/status").json()["session_id"] == sid
        fake.on = False
        off = c.post("/api/power", json={"on": False}, headers=H).json()
        assert off["on"] is False
        out = started_out + capsys.readouterr().out
        temps = _temps(out)
        assert any(t["sid"] == sid and t["on"] is True for t in temps)
        assert any(t["sid"] == sid and t["on"] is False for t in temps)
        summaries = _summaries(out)
        assert len(summaries) == 1 and summaries[0]["sid"] == sid
        assert "SAUNA_POWER" in out and '"on":false' in out.replace(" ", "")


def test_full_hour_logs_about_sixty_readings(monkeypatch, capsys):
    app, fake, _ = make(monkeypatch)
    fake.current = 40.0
    fake.target = 82
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        sid = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()["session_id"]
        for i in range(59):
            fake.current = 40.0 + i * 0.7
            app.state.sauna["cache"] = None
            app.state.sauna["last_temp_at"] = time.time() - 60
            asyncio.run(app.state.run_notices())
        fake.on = False
        app.state.sauna["cache"] = None
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        temps = [t for t in _temps(out) if t["sid"] == sid]
        on_temps = [t for t in temps if t["on"]]
        assert 58 <= len(on_temps) <= 62
        assert temps[-1]["on"] is False
        assert len(_summaries(out)) == 1
        assert "SAUNA_POWER" in out


def test_external_start_logs_without_a_phone(monkeypatch, capsys):
    app, fake, _ = make(monkeypatch)
    fake.current = 30.0
    with TestClient(app) as c:
        asyncio.run(app.state.run_notices())  # observe heater off first
        fake.on = True
        fake.remaining = 60
        app.state.sauna["cache"] = None
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        temps = _temps(out)
        assert temps and temps[0]["on"] is True
        sid = temps[0]["sid"]
        fake.current = 40.0
        app.state.sauna["cache"] = None
        app.state.sauna["last_temp_at"] = time.time() - 60
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        assert any(t["sid"] == sid for t in _temps(out))


def test_restart_mid_session_keeps_the_same_id(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SAUNA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SAUNA_PIN", "2468")
    monkeypatch.setenv("SAUNA_USERS", "")
    monkeypatch.setenv("SAUNA_MOCK", "0")
    monkeypatch.setenv("HARVIA_USER", "u")
    monkeypatch.setenv("HARVIA_PASS", "p")
    monkeypatch.setattr(main.asyncio, "sleep", _fast_sleep)
    fake = FakeSauna()
    fake.current = 40.0
    app1 = main.create_app(client=fake, settings=main.Settings())
    with TestClient(app1) as c:
        login(c)
        sid = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()["session_id"]
        assert sid
    fake.on = True
    fake.remaining = 40
    app2 = main.create_app(client=fake, settings=main.Settings())
    with TestClient(app2) as c:
        asyncio.run(app2.state.run_notices())
        login(c)
        assert c.get("/api/status").json()["session_id"] == sid
        fake.on = False
        app2.state.sauna["cache"] = None
        asyncio.run(app2.state.run_notices())
        out = capsys.readouterr().out
        assert any(t["sid"] == sid for t in _temps(out))
        assert any(s["sid"] == sid for s in _summaries(out))


def test_target_change_keeps_logging_the_same_session(monkeypatch, capsys):
    app, fake, _ = make(monkeypatch)
    fake.current = 70.0
    with TestClient(app) as c:
        login(c)
        sid = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()["session_id"]
        c.post("/api/target", json={"temp_f": 180}, headers=H)
        fake.current = 75.0
        app.state.sauna["cache"] = None
        app.state.sauna["last_temp_at"] = time.time() - 60
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        temps = [t for t in _temps(out) if t["sid"] == sid]
        assert len(temps) >= 2
        assert temps[-1]["target_f"] == 180
        assert c.get("/api/status").json()["session_id"] == sid


def test_turn_off_from_the_app_and_from_the_heater(monkeypatch, capsys):
    app, fake, _ = make(monkeypatch)
    fake.current = 50.0
    with TestClient(app) as c:
        login(c)
        sid1 = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()["session_id"]
        c.post("/api/power", json={"on": False}, headers=H)
        sid2 = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()["session_id"]
        fake.on = False
        app.state.sauna["cache"] = None
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        summaries = _summaries(out)
        assert {s["sid"] for s in summaries} == {sid1, sid2}
        assert sum(1 for s in summaries if s["sid"] == sid1) == 1
        assert sum(1 for s in summaries if s["sid"] == sid2) == 1
        assert any(t["sid"] == sid1 and t["on"] is False for t in _temps(out))
        assert any(t["sid"] == sid2 and t["on"] is False for t in _temps(out))


def test_skipped_reading_logs_a_reason(monkeypatch, capsys):
    app, fake, _ = make(monkeypatch)
    fake.on = True
    fake.current = None
    with TestClient(app):
        asyncio.run(app.state.run_notices())
        out = capsys.readouterr().out
        assert "SAUNA_TEMP_SKIP" in out
        assert "no temperature" in out or "no-temp" in out or "missing" in out


def test_keep_awake_only_while_heater_is_on(monkeypatch):
    app, fake, _ = make(monkeypatch)
    pings = []

    async def fake_ping():
        pings.append(time.time())

    app.state.keep_awake_ping = fake_ping
    fake.on = True
    fake.remaining = 50
    with TestClient(app):
        asyncio.run(app.state.run_notices())
        asyncio.run(app.state.keep_awake())
        assert pings
        fake.on = False
        app.state.sauna["cache"] = None
        asyncio.run(app.state.run_notices())
        n = len(pings)
        asyncio.run(app.state.keep_awake())
        assert len(pings) == n
