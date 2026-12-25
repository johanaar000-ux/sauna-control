"""Measured peaks, private traces, gaps, and visit guesses."""
import json
import time

from fastapi.testclient import TestClient

from app.temps import (
    DROP_HEAT_F,
    DROP_HOLD_F,
    GAP_MAX_S,
    detect_visits,
    measured_peak,
)
from tests.test_app import H, login, make


def _pts(temps, start=1_700_000_000, step=60, target=180, on=1):
    return [
        {"t": start + i * step, "f": f, "target_f": target, "on": on}
        for i, f in enumerate(temps)
    ]


def test_measured_peak_ignores_off_and_target():
    readings = _pts([150, 160, 171, 168], target=190)
    readings.append({"t": readings[-1]["t"] + 60, "f": 188, "target_f": 190, "on": 0})
    assert measured_peak(readings) == 171


def test_detects_a_real_steam_drop():
    readings = _pts([150, 156, 162, 168, 160, 166, 172], target=180)
    visits = detect_visits(readings)
    assert len(visits) == 1
    assert visits[0]["drop_f"] >= DROP_HEAT_F
    assert visits[0]["peak_f"] == 168
    assert visits[0]["low_f"] == 160


def test_noise_and_one_degree_steps_are_not_visits():
    readings = _pts([176, 174, 176, 174, 176, 175, 176], target=176)
    assert detect_visits(readings) == []


def test_thermostat_cycling_near_target_is_not_a_visit():
    readings = _pts([176, 178, 180, 176, 174, 176, 178, 180, 176], target=176)
    visits = detect_visits(readings)
    assert visits == []
    # A dip smaller than the hold threshold stays ignored even if it is real cycling.
    assert 180 - 174 < DROP_HOLD_F


def test_lowering_the_target_is_not_a_visit():
    readings = []
    start = 1_700_000_000
    temps = [176, 178, 180, 178, 174, 170, 166, 162]
    targets = [180, 180, 180, 160, 160, 160, 160, 160]
    for i, (f, tgt) in enumerate(zip(temps, targets)):
        readings.append({"t": start + i * 60, "f": f, "target_f": tgt, "on": 1})
    assert detect_visits(readings) == []


def test_turning_off_is_not_a_visit():
    readings = _pts([160, 166, 172, 176, 178], target=180)
    off_at = readings[-1]["t"] + 60
    for i, f in enumerate([170, 164, 158, 150]):
        readings.append({"t": off_at + i * 60, "f": f, "target_f": 180, "on": 0})
    assert detect_visits(readings) == []


def test_a_gap_is_not_read_as_a_drop():
    readings = _pts([170, 174, 176, 178], target=180)
    later = readings[-1]["t"] + GAP_MAX_S + 60
    readings.extend([
        {"t": later, "f": 160, "target_f": 180, "on": 1},
        {"t": later + 60, "f": 162, "target_f": 180, "on": 1},
        {"t": later + 120, "f": 164, "target_f": 180, "on": 1},
    ])
    assert detect_visits(readings) == []


def _blob_text(payload) -> str:
    return json.dumps(payload)


def test_recording_lifecycle_peak_and_private_logs(monkeypatch, capsys):
    app, fake, _ = make(monkeypatch)
    fake.current = 70.0  # 158 F
    fake.target = 77     # 171 F
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Dad"}, headers=H)
        on = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()
        sid = on["session_id"]
        assert sid
        sessions = c.get("/api/sessions").json()["sessions"]
        assert sessions[0]["peak_f"] == 158
        assert sessions[0]["target_f"] == 171

        fake.current = 80.0  # 176 F, above the set point
        app.state.sauna["cache"] = None
        app.state.sauna["last_temp_at"] = 0
        status = c.get("/api/status").json()
        assert status["current_f"] == 176
        sessions = c.get("/api/sessions").json()["sessions"]
        assert sessions[0]["peak_f"] == 176

        fake.current = 78.0
        app.state.sauna["cache"] = None
        app.state.sauna["last_temp_at"] = 0
        c.get("/api/status")
        assert c.get("/api/sessions").json()["sessions"][0]["peak_f"] == 176

        off = c.post("/api/power", json={"on": False}, headers=H).json()
        assert off["on"] is False
        done = c.get("/api/sessions").json()["sessions"][0]
        assert done["peak_f"] == 176
        board = c.get("/api/sessions").json()["leaderboard"]["all"]["rows"]
        dad = next(r for r in board if r["name"] == "Dad")
        assert dad["hottest"] == 176

        out = capsys.readouterr().out
        assert "SAUNA_TEMP " in out
        assert "SAUNA_VISIT " in out
        assert sid in out
        assert "dev1" not in out
        assert "2468" not in out
        temps = [json.loads(line.split(" ", 1)[1]) for line in out.splitlines() if line.startswith("SAUNA_TEMP ")]
        assert temps
        assert all(set(row) <= {"sid", "ts", "f", "target_f", "on"} for row in temps)
        assert any(row["f"] == 176 and row["on"] is True for row in temps)
        assert any(row["sid"] == sid for row in temps)


def test_private_readings_never_leave_the_server(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.current = 70.0
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Aaron"}, headers=H)
        c.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        fake.current = 82.0
        app.state.sauna["cache"] = None
        app.state.sauna["last_temp_at"] = 0
        c.get("/api/status")
        # Plant a guessed visit on the private trace so a leak would be obvious.
        sid = c.get("/api/status").json()["session_id"]
        app.state.blob.doc["traces"][sid]["readings"].extend([
            [int(time.time()) - 180, 178, 180, 1],
            [int(time.time()) - 120, 168, 180, 1],
            [int(time.time()) - 60, 174, 180, 1],
        ])
        app.state.blob.doc["sessions"][0]["readings"] = [{"f": 168}]
        app.state.blob.doc["sessions"][0]["visits"] = [{"guess": True}]

        bodies = [
            c.get("/health").json(),
            c.get("/api/me").json(),
            c.get("/api/status").json(),
            c.get("/api/sessions").json(),
            c.get("/api/vault").json(),
            c.get("/api/schedules").json(),
        ]
        blob = _blob_text(bodies)
        for leak in ("SAUNA_TEMP", "SAUNA_VISIT", "readings", "visits", "traces", "guess"):
            assert leak not in blob
        sessions = c.get("/api/sessions").json()["sessions"][0]
        assert "peak_f" in sessions
        vault_session = c.get("/api/vault").json()["vault"]["sessions"][0]
        assert "peak_f" in vault_session
        assert "readings" not in vault_session
        assert "traces" not in c.get("/api/vault").json()["vault"]

        # A phone must not be able to push private traces back in.
        planted = c.post("/api/vault", json={"vault": {
            "sessions": [{
                "id": "leak1",
                "by": "Dad",
                "at": time.time() - 50,
                "target_f": 180,
                "peak_f": 170,
                "updated_at": time.time(),
                "readings": [[1, 2, 3, 1]],
                "visits": [{"kind": "guess"}],
            }],
            "traces": {"leak1": {"readings": [[1, 170, 180, 1]]}},
        }}, headers=H).json()["vault"]
        assert "traces" not in planted
        leaked = next(s for s in planted["sessions"] if s["id"] == "leak1")
        assert leaked["peak_f"] == 170
        assert "readings" not in leaked and "visits" not in leaked


def test_recording_does_not_invent_points_across_a_gap(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.current = 70.0
    with TestClient(app) as c:
        login(c)
        c.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        sid = c.get("/api/status").json()["session_id"]
        first = list(app.state.blob.trace_for(sid)["readings"])
        assert len(first) >= 1
        # Pretend the service slept: last stored point is old, current temp is lower.
        old = first[-1]
        old[0] = int(time.time()) - 20 * 60
        app.state.blob.doc["traces"][sid]["readings"] = [old]
        app.state.sauna["last_temp_at"] = old[0]
        fake.current = 60.0
        app.state.sauna["cache"] = None
        c.get("/api/status")
        readings = app.state.blob.trace_for(sid)["readings"]
        assert len(readings) == 2
        assert readings[1][0] - readings[0][0] > GAP_MAX_S
        assert detect_visits(readings) == []


def test_old_target_only_session_stays_out_of_hottest(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Aaron"}, headers=H)
        now = time.time()
        app.state.blob.doc["sessions"] = [{
            "id": "old1", "by": "Dad", "at": now - 3600, "target_f": 189,
            "minutes": 40, "updated_at": now,
        }]
        body = c.get("/api/sessions").json()
        dad = next(r for r in body["leaderboard"]["all"]["rows"] if r["name"] == "Dad")
        assert dad["hottest"] is None
        assert dad["avg_target"] == 189
        assert dad["peak_label"] == "–"
        kinds = [h["kind"] for h in body["leaderboard"]["all"]["highlights"]]
        assert "hottest" not in kinds
        assert "peak_f" not in body["sessions"][0]
