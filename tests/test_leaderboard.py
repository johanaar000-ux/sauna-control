"""Ranking for the Family leaderboard."""
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.leaderboard import all_boards, build_leaderboard, format_minutes
from tests.test_app import H, login, make

TZ = "America/Los_Angeles"
ZONE = ZoneInfo(TZ)


def _at(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=ZONE).timestamp()


def test_empty_roster_stays_a_leaderboard():
    now = _at(2026, 12, 16)
    board = build_leaderboard(["Aaron", "Dad"], [], now, "week", you="Aaron", tz_name=TZ)
    assert board["quiet"] is True
    assert board["note"] == "No steam yet this week."
    assert board["highlight"] is None
    assert board["highlights"] == []
    assert [r["name"] for r in board["rows"]] == ["Aaron", "Dad"]
    assert all(r["count"] == 0 and r["medal"] == "" and r["idle"] is True for r in board["rows"])
    assert board["rows"][0]["you"] is True and board["rows"][1]["you"] is False


def test_rank_counts_minutes_streak_and_zeros():
    now = _at(2026, 12, 16, 18)
    sessions = [
        {"by": "Dad", "at": _at(2026, 12, 16, 8), "target_f": 180, "minutes": 40},
        {"by": "Dad", "at": _at(2026, 12, 15, 8), "target_f": 176, "minutes": 50},
        {"by": "Aaron", "at": _at(2026, 12, 16, 9), "target_f": 189, "minutes": 30},
        {"by": "Mom", "at": _at(2026, 11, 20, 9), "target_f": 170, "minutes": 60},
    ]
    week = build_leaderboard(["Aaron", "Dad"], sessions, now, "week", you="Aaron", tz_name=TZ)
    assert [r["name"] for r in week["rows"]] == ["Dad", "Aaron", "Mom"]
    assert [r["count"] for r in week["rows"]] == [2, 1, 0]
    assert [r["medal"] for r in week["rows"]] == ["gold", "silver", ""]
    dad, aaron, mom = week["rows"]
    assert dad["minutes"] == 90 and dad["streak"] == 2
    assert aaron["you"] is True and aaron["streak"] == 1 and aaron["minutes"] == 30
    assert mom["count"] == 0
    assert week["quiet"] is False
    assert week["highlight"]["kind"] == "streak"
    assert week["highlight"]["name"] == "Dad"
    assert "2 days" in week["highlight"]["text"]

    month = build_leaderboard(["Aaron", "Dad"], sessions, now, "month", you="Aaron", tz_name=TZ)
    assert [r["name"] for r in month["rows"]] == ["Dad", "Aaron", "Mom"]
    assert month["rows"][2]["count"] == 0

    whole = build_leaderboard(["Aaron", "Dad"], sessions, now, "all", you="Dad", tz_name=TZ)
    assert [r["name"] for r in whole["rows"]] == ["Dad", "Mom", "Aaron"]
    assert [r["count"] for r in whole["rows"]] == [2, 1, 1]
    assert whole["rows"][0]["you"] is True
    assert whole["rows"][1]["name"] == "Mom" and whole["rows"][1]["medal"] == "silver"
    assert whole["rows"][2]["medal"] == "bronze"


def test_hottest_when_nobody_has_a_streak():
    now = _at(2026, 12, 16, 18)
    sessions = [
        {"by": "Aaron", "at": _at(2026, 12, 10, 8), "target_f": 189, "peak_f": 182, "minutes": 25},
        {"by": "Dad", "at": _at(2026, 12, 2, 8), "target_f": 170, "peak_f": 168, "minutes": 20},
    ]
    week = build_leaderboard(["Aaron", "Dad"], sessions, now, "week", tz_name=TZ)
    assert week["rows"][0]["name"] == "Aaron" and week["rows"][0]["streak"] < 2
    assert week["highlight"]["kind"] == "hottest"
    assert week["highlight"]["text"] == "Hottest · Aaron · 182°"
    assert week["rows"][0]["hottest"] == 182


def test_target_only_sessions_are_not_a_hottest_peak():
    now = _at(2026, 12, 16, 18)
    sessions = [
        {"by": "Aaron", "at": _at(2026, 12, 10, 8), "target_f": 189, "minutes": 25},
        {"by": "Dad", "at": _at(2026, 12, 2, 8), "target_f": 170, "minutes": 20},
    ]
    board = build_leaderboard(["Aaron", "Dad"], sessions, now, "all", tz_name=TZ)
    aaron = next(r for r in board["rows"] if r["name"] == "Aaron")
    dad = next(r for r in board["rows"] if r["name"] == "Dad")
    assert aaron["hottest"] is None and dad["hottest"] is None
    assert aaron["avg_target"] == 189 and dad["avg_target"] == 170
    assert aaron["peak_label"] == "–" and dad["peak_label"] == "–"
    kinds = [h["kind"] for h in board["highlights"]]
    assert "hottest" not in kinds
    assert board["highlight"] is None or board["highlight"]["kind"] != "hottest"


def test_api_leaderboard_and_manifest(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Aaron"}, headers=H)
        body = c.get("/api/sessions").json()
        assert [r["name"] for r in body["leaderboard"]["week"]["rows"]] == ["Aaron", "Dad"]
        assert body["leaderboard"]["week"]["quiet"] is True
        now = time.time()
        app.state.blob.doc["sessions"] = [{
            "id": "s1", "by": "Dad", "at": now - 3600, "target_f": 180,
            "minutes": 40, "updated_at": now,
        }]
        rows = c.get("/api/sessions").json()["leaderboard"]["all"]["rows"]
        assert rows[0]["name"] == "Dad" and rows[0]["count"] == 1 and rows[0]["minutes"] == 40
        assert rows[1]["name"] == "Aaron" and rows[1]["count"] == 0 and rows[1]["you"] is True

        manifest = c.get("/manifest.json")
        assert manifest.status_code == 200
        assert manifest.headers["content-type"].startswith("application/manifest+json")
        data = manifest.json()
        assert data["name"] == "Sauna" and data["short_name"] == "Sauna"
        assert data["start_url"] == "/" and data["scope"] == "/"
        assert data["display"] == "standalone"
        assert data["theme_color"] == "#0b0b0d" and data["background_color"] == "#0b0b0d"
        icons = {(i["sizes"], i.get("purpose", "any")): i["src"] for i in data["icons"]}
        assert icons[("192x192", "any")].endswith("icon-192.png")
        assert icons[("512x512", "any")].endswith("icon-512.png")
        assert "maskable" in icons[("512x512", "maskable")]
        assert c.get(icons[("512x512", "maskable")]).status_code == 200
        web = c.get("/manifest.webmanifest")
        assert web.json() == data

    root = Path(__file__).resolve().parents[1]
    sw = (root / "app/static/sw.js").read_text()
    html = (root / "app/static/index.html").read_text()
    assert "fetch" in sw and "sauna-shell" in sw and "caches.delete" in sw
    assert "apple-mobile-web-app-capable" in html
    assert "apple-touch-icon" in html
    assert 'name="theme-color"' in html
    assert "beforeinstallprompt" in (root / "app/static/app.js").read_text()
    assert "navigator.vibrate" in (root / "app/static/app.js").read_text()
    css = (root / "app/static/style.css").read_text()
    assert "100dvh" in css and "100svh" in css and "100vh" in css
    assert "system-ui" in css and "Roboto" in css
    assert "-webkit-tap-highlight-color: transparent" in css
    assert "whoGrid" in html and "boardPodium" in html and "boardHighlights" in html
    assert json.loads((root / "app/static/manifest.webmanifest").read_text())["display"] == "standalone"


def test_format_minutes_is_human():
    assert format_minutes(0) == "0m"
    assert format_minutes(40) == "40m"
    assert format_minutes(60) == "1h"
    assert format_minutes(105) == "1h 45m"


SIX = ["Aaron", "Dad", "Leo", "Joel", "Paul H", "Jarrett T"]


def test_six_person_board_stats_ties_and_highlights():
    now = _at(2026, 12, 16, 18)
    sessions = [
        {"by": "Aaron", "at": _at(2026, 12, 16, 8), "target_f": 189, "peak_f": 184, "minutes": 40},
        {"by": "Aaron", "at": _at(2026, 12, 15, 8), "target_f": 185, "peak_f": 181, "minutes": 35},
        {"by": "Aaron", "at": _at(2026, 12, 14, 8), "target_f": 180, "peak_f": 178, "minutes": 30},
        {"by": "Dad", "at": _at(2026, 12, 16, 9), "target_f": 176, "peak_f": 174, "minutes": 50},
        {"by": "Dad", "at": _at(2026, 12, 15, 9), "target_f": 176, "peak_f": 173, "minutes": 55},
        {"by": "Leo", "at": _at(2026, 12, 16, 10), "target_f": 180, "peak_f": 177, "minutes": 45},
        {"by": "Leo", "at": _at(2026, 12, 13, 10), "target_f": 170, "peak_f": 168, "minutes": 40},
        {"by": "Joel", "at": _at(2026, 12, 16, 11), "target_f": 170, "peak_f": 166, "minutes": 45},
        {"by": "Joel", "at": _at(2026, 12, 12, 11), "target_f": 170, "peak_f": 165, "minutes": 40},
        {"by": "Paul H", "at": _at(2026, 12, 11, 11), "target_f": 165, "peak_f": 160, "minutes": 25},
    ]
    week = build_leaderboard(SIX, sessions, now, "week", you="Joel", tz_name=TZ)
    names = [r["name"] for r in week["rows"]]
    assert names[:3] == ["Aaron", "Dad", "Leo"]
    assert names[3:] == ["Joel", "Paul H", "Jarrett T"]
    aaron, dad, leo, joel, paul, jarrett = week["rows"]
    assert aaron["count"] == 3 and aaron["minutes"] == 105 and aaron["time_label"] == "1h 45m"
    assert aaron["streak"] == 3 and aaron["hottest"] == 184 and aaron["avg_target"] == 185
    assert aaron["medal"] == "gold" and aaron["progress"] == 100
    assert dad["count"] == 2 and dad["time_label"] == "1h 45m" and dad["medal"] == "silver"
    assert leo["count"] == 2 and leo["minutes"] == 85 and leo["rank"] == 3 and leo["tied"] is True
    assert joel["you"] is True and joel["count"] == 2 and joel["rank"] == 3 and joel["medal"] == "bronze"
    assert paul["count"] == 1 and paul["idle"] is False and paul["rank"] == 5
    assert jarrett["count"] == 0 and jarrett["idle"] is True and jarrett["medal"] == ""
    assert jarrett["progress"] == 0 and jarrett["time_label"] == ""
    kinds = [h["kind"] for h in week["highlights"]]
    assert kinds == ["streak", "hottest", "time"]
    assert week["highlights"][0]["name"] == "Aaron" and week["highlights"][0]["detail"] == "3 days"
    assert week["highlights"][1]["name"] == "Aaron" and week["highlights"][1]["detail"] == "184°"
    assert week["highlights"][2]["name"] == "Aaron" and week["highlights"][2]["detail"] == "1h 45m"
    assert week["highlight"]["kind"] == "streak"


def test_ties_share_rank_and_medal():
    now = _at(2026, 12, 16, 18)
    sessions = [
        {"by": "Aaron", "at": _at(2026, 12, 16, 8), "target_f": 180, "minutes": 40},
        {"by": "Aaron", "at": _at(2026, 12, 15, 8), "target_f": 180, "minutes": 40},
        {"by": "Dad", "at": _at(2026, 12, 16, 9), "target_f": 176, "minutes": 40},
        {"by": "Dad", "at": _at(2026, 12, 14, 9), "target_f": 176, "minutes": 40},
        {"by": "Leo", "at": _at(2026, 12, 16, 10), "target_f": 170, "minutes": 30},
        {"by": "Joel", "at": _at(2026, 12, 10, 10), "target_f": 165, "minutes": 20},
    ]
    week = build_leaderboard(SIX, sessions, now, "week", you="Aaron", tz_name=TZ)
    aaron, dad, leo = week["rows"][:3]
    assert aaron["rank"] == 1 and dad["rank"] == 1
    assert aaron["tied"] is True and dad["tied"] is True
    assert aaron["medal"] == "gold" and dad["medal"] == "gold"
    assert leo["rank"] == 3 and leo["medal"] == "bronze" and leo["tied"] is False
    idle = [r for r in week["rows"] if r["idle"]]
    assert [r["name"] for r in idle] == ["Paul H", "Jarrett T"]
    assert all(r["tied"] is True and r["medal"] == "" for r in idle)


def test_six_names_on_sessions_api(monkeypatch):
    monkeypatch.setenv("SAUNA_NAMES", "Aaron,Dad,Leo,Joel,Paul H,Jarrett T")
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        c.post("/api/name", json={"name": "Paul H"}, headers=H)
        body = c.get("/api/sessions").json()
        assert body["names"] == SIX
        rows = body["leaderboard"]["week"]["rows"]
        assert [r["name"] for r in rows] == SIX
        assert all(r["count"] == 0 for r in rows)
        assert rows[4]["you"] is True
        now = time.time()
        app.state.blob.doc["sessions"] = [
            {"id": "s1", "by": "Leo", "at": now - 3600, "target_f": 180, "peak_f": 176, "minutes": 40, "updated_at": now},
            {"id": "s2", "by": "Jarrett T", "at": now - 7200, "target_f": 188, "peak_f": 183, "minutes": 50, "updated_at": now},
        ]
        rows = c.get("/api/sessions").json()["leaderboard"]["all"]["rows"]
        assert rows[0]["name"] == "Jarrett T" and rows[0]["hottest"] == 183
        assert rows[1]["name"] == "Leo" and rows[1]["time_label"] == "40m"
        paul = next(r for r in rows if r["name"] == "Paul H")
        assert paul["you"] is True and paul["idle"] is True
