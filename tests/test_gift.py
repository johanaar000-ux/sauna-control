"""Aaron sees the new app until Christmas morning. Everyone else keeps yesterday's page."""
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.gift import gift_revealed, new_ui_for, push_audience
from tests.test_app import H, login, make

PT = ZoneInfo("America/Los_Angeles")


def test_reveal_clock():
    early = datetime(2026, 12, 16, 9, tzinfo=PT)
    morning = datetime(2026, 12, 25, 6, tzinfo=PT)
    assert gift_revealed("2026-12-25T06:00:00-08:00", early) is False
    assert gift_revealed("2026-12-25T06:00:00-08:00", morning) is True
    assert gift_revealed("now", early) is True
    assert gift_revealed("2026-12-01T00:00:00-08:00", early) is True
    assert new_ui_for("Dad", revealed=False) is False
    assert new_ui_for(" aaron ", revealed=False) is True
    assert new_ui_for("", revealed=False) is False
    assert new_ui_for("Dad", revealed=True) is True


def test_new_notices_stay_with_aaron_until_reveal():
    subs = [{"_name": "Dad"}, {"_name": "Aaron"}, {"_name": "Mom"}]
    for tag in ("sauna-hot", "sauna-ending", "sauna-stall", "sauna-cold", "sauna-missed", "sauna-streak"):
        got = [s["_name"] for s in push_audience(subs, tag, revealed=False)]
        assert got == ["Aaron"], tag
        assert len(push_audience(subs, tag, revealed=True)) == 3
    # Yesterday's "someone turned it on" still reaches the whole family.
    assert len(push_audience(subs, "sauna-on", revealed=False)) == 3
    assert len(push_audience(subs, "sauna-lockout-phone", revealed=False)) == 3


def test_shell_follows_the_name_then_the_reveal(monkeypatch):
    monkeypatch.setenv("SAUNA_GIFT_REVEAL", "2099-01-01T00:00:00-08:00")
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        home = c.get("/")
        assert home.status_code == 200
        assert "/static/legacy/style.css" in home.text
        assert "boardSeg" not in home.text
        assert "sauna_ui=new" not in home.headers.get("set-cookie", "")

        login(c)
        assert "/static/legacy/style.css" in c.get("/").text
        assert c.get("/api/me").json()["ui"] == "legacy"

        dad = c.post("/api/name", json={"name": "Dad"}, headers=H)
        assert dad.json()["ui"] == "legacy"
        page = c.get("/")
        assert "/static/legacy/style.css" in page.text
        assert "sauna_ui=new" not in (page.headers.get("set-cookie") or "")

        mom = c.post("/api/name", json={"name": "Aunt"}, headers=H)
        assert mom.json()["ui"] == "legacy"
        assert "boardSeg" not in c.get("/").text

        aaron = c.post("/api/name", json={"name": "aaron"}, headers=H)
        assert aaron.json()["ui"] == "new"
        page = c.get("/")
        assert 'id="boardSeg"' in page.text
        assert "Merry Christmas" in page.text
        assert "sauna_ui=new" in page.headers.get("set-cookie", "")
        assert c.get("/api/me").json()["ui"] == "new"
        assert c.get("/api/me").json()["revealed"] is False

        back = c.post("/api/name", json={"name": "Dad"}, headers=H)
        assert back.json()["ui"] == "legacy"
        assert "/static/legacy/app.js" in c.get("/").text

        monkeypatch.setenv("SAUNA_GIFT_REVEAL", "now")
        revealed = c.get("/")
        assert 'id="boardSeg"' in revealed.text
        assert c.get("/api/me").json()["revealed"] is True
        assert c.get("/api/me").json()["ui"] == "new"
