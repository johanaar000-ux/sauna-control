"""Ranking for the Family leaderboard."""
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.leaderboard import all_boards, build_leaderboard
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
    assert [r["name"] for r in board["rows"]] == ["Aaron", "Dad"]
    assert all(r["count"] == 0 and r["medal"] == "" for r in board["rows"])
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
        {"by": "Aaron", "at": _at(2026, 12, 10, 8), "target_f": 189, "minutes": 25},
        {"by": "Dad", "at": _at(2026, 12, 2, 8), "target_f": 170, "minutes": 20},
    ]
    week = build_leaderboard(["Aaron", "Dad"], sessions, now, "week", tz_name=TZ)
    assert week["rows"][0]["name"] == "Aaron" and week["rows"][0]["streak"] < 2
    assert week["highlight"]["kind"] == "hottest"
    assert week["highlight"]["text"] == "Hottest · Aaron · 189°"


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
    assert json.loads((root / "app/static/manifest.webmanifest").read_text())["display"] == "standalone"
