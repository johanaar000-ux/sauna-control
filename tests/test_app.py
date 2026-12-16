import os
import time

os.environ["SAUNA_NO_AUTOAPP"] = "1"

import pytest
from fastapi.testclient import TestClient

from app import main
from app.harvia import MockClient, SaunaState


class FakeSauna:
    """Deterministic fake Harvia device."""
    backend = "fake"

    def __init__(self):
        self.on = False
        self.current = 70.0   # 158 F
        self.target = 77      # 171 F
        self.remaining = None
        self.on_time = 60
        self.ignore_on = False
        self.sent = []

    async def list_devices(self):
        return ["dev1"]

    async def get_state(self, device_id):
        return SaunaState(device_id=device_id, on=self.on, current_c=self.current, target_c=self.target,
                          remaining_min=self.remaining, on_time_min=self.on_time, backend="fake")

    async def set_active(self, device_id, on):
        self.sent.append(("active", on))
        if on and self.ignore_on:
            return
        self.on = on
        if on:
            self.remaining = float(self.on_time)

    async def set_target_c(self, device_id, c):
        self.sent.append(("target", c))
        self.target = c


class MemStore:
    kind = "memory"
    def __init__(self): self.items = {}
    async def all(self): return list(self.items.values())
    async def put(self, s): self.items[s["endpoint"]] = s
    async def delete(self, e): self.items.pop(e, None)


def make(monkeypatch, users=None, pin="2468"):
    monkeypatch.setenv("SAUNA_PIN", pin)
    monkeypatch.setenv("SAUNA_USERS", users or "")
    monkeypatch.setenv("SAUNA_MOCK", "0")
    monkeypatch.setenv("HARVIA_USER", "test-user")
    monkeypatch.setenv("HARVIA_PASS", "test-pass")
    monkeypatch.setattr(main.asyncio, "sleep", _fast_sleep)
    fake = FakeSauna()
    store = MemStore()
    app = main.create_app(client=fake, store=store, settings=main.Settings())
    return app, fake, store


async def _fast_sleep(_):
    return None


H = {"X-Sauna": "1"}


def login(c, pin="2468"):
    r = c.post("/api/login", json={"pin": pin})
    assert r.status_code == 200, r.text
    return r


def test_health_and_page(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.get("/health").json()["ok"] is True
        assert c.get("/").status_code == 200
        assert c.get("/sw.js").status_code == 200
        assert c.get("/manifest.webmanifest").status_code == 200
        css = c.get("/static/style.css")
        js = c.get("/static/app.js")
        assert css.status_code == 200 and js.status_code == 200
        assert css.headers["cache-control"] == "no-cache"
        assert js.headers["cache-control"] == "no-cache"
        assert c.get("/").headers["cache-control"] == "no-cache"
        assert c.get("/manifest.webmanifest").headers["cache-control"] == "no-cache"


def test_requires_pin(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.get("/api/status").status_code == 401
        assert c.post("/api/power", json={"on": True, "confirm": True}, headers=H).status_code == 401
        assert c.post("/api/login", json={"pin": "0000"}).status_code == 401
        login(c)
        r = c.get("/api/status")
        assert r.status_code == 200
        d = r.json()
        assert d["on"] is False and d["current_f"] == 158 and d["target_f"] == 171
        assert d["hot_by"] is None


def test_pin_rate_limit(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        for _ in range(5):
            assert c.post("/api/login", json={"pin": "1111"}).status_code == 401
        assert c.post("/api/login", json={"pin": "2468"}).status_code == 429


def test_csrf_header_required(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        assert c.post("/api/power", json={"on": False}).status_code == 403
        assert fake.sent == []


def test_turn_on_needs_confirm(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        r = c.post("/api/power", json={"on": True}, headers=H)
        assert r.status_code == 400
        assert fake.sent == []


def test_turn_on_off_and_hot_by(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.current = 21.0  # ~70 F start
    with TestClient(app) as c:
        login(c)
        r = c.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["on"] is True
        assert fake.sent[-1] == ("active", True)
        # session 60 min, just started -> hot by ~ now + 60 min
        assert abs(d["hot_by"] - (time.time() + 3600)) < 30
        # 20 minutes elapsed on the device countdown: hot-by stays start + ~60
        fake.remaining = 40
        fake.current = 45.0
        app.state.sauna["cache"] = None
        d = c.get("/api/status").json()
        assert abs(d["hot_by"] - (time.time() + 40 * 60)) < 60
        # reaches target -> Hot now, no hot_by
        fake.current = 78
        app.state.sauna["cache"] = None
        d = c.get("/api/status").json()
        assert d["hot"] is True and d["hot_by"] is None
        # heater turns itself off after the hour: real state read
        fake.on = False
        app.state.sauna["cache"] = None
        d = c.get("/api/status").json()
        assert d["on"] is False and d["hot_by"] is None and d["hot"] is False
        # manual off
        fake.on = True
        r = c.post("/api/power", json={"on": False}, headers=H)
        assert r.json()["on"] is False


def test_on_refused_by_device_warns(monkeypatch):
    app, fake, _ = make(monkeypatch)
    fake.ignore_on = True
    with TestClient(app) as c:
        login(c)
        d = c.post("/api/power", json={"on": True, "confirm": True}, headers=H).json()
        assert d["on"] is False and "didn't turn on" in d["warning"]


def test_target_clamp_and_conversion(monkeypatch):
    app, fake, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        c.post("/api/target", json={"temp_f": 250}, headers=H)
        assert fake.sent[-1] == ("target", 87)  # 190 F cap, rounded inward (87 C = 188.6 F)
        c.post("/api/target", json={"temp_f": 50}, headers=H)
        assert fake.sent[-1] == ("target", 58)  # 135 F floor, rounded inward (58 C = 136.4 F)
        d = c.get("/api/status").json()
        assert d["min_f"] == 136 and d["max_f"] == 189
        r = c.post("/api/target", json={"temp_f": 171}, headers=H)
        assert fake.sent[-1] == ("target", 77)
        assert r.json()["target_f"] == 171
        assert c.post("/api/target", json={"temp_f": "abc"}, headers=H).status_code == 400


def test_per_person_pins_and_names(monkeypatch):
    app, _, store = make(monkeypatch, users='{"Aaron": "1111", "Dad": "2222", "Brother": "3333"}')
    with TestClient(app) as c:
        login(c, "2222")
        assert c.get("/api/me").json()["name"] == "Dad"


def test_shared_pin_name_pick(monkeypatch):
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        login(c)
        assert c.get("/api/me").json()["name"] == ""
        r = c.post("/api/name", json={"name": "Brother"}, headers=H)
        assert r.json()["name"] == "Brother"
        assert c.get("/api/me").json()["name"] == "Brother"


def test_push_subscribe_and_notify_excludes_sender(monkeypatch):
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    app, fake, store = make(monkeypatch)
    sent = []

    import pywebpush
    def fake_webpush(subscription_info, data, **kw):
        sent.append((subscription_info["endpoint"], data))
    monkeypatch.setattr(pywebpush, "webpush", fake_webpush)

    with TestClient(app) as aaron, TestClient(app) as dad:
        login(aaron); login(dad)
        aaron.post("/api/name", json={"name": "Aaron"}, headers=H)
        dad.post("/api/name", json={"name": "Dad"}, headers=H)
        for cl, ep in ((aaron, "https://push.example/aaron"), (dad, "https://push.example/dad")):
            r = cl.post("/api/push/subscribe", headers=H,
                        json={"subscription": {"endpoint": ep, "keys": {"p256dh": "x", "auth": "y"}}})
            assert r.status_code == 200
        assert len(store.items) == 2
        aaron.post("/api/power", json={"on": True, "confirm": True}, headers=H)
        time.sleep(0.3)
        eps = [e for e, _ in sent]
        assert "https://push.example/dad" in eps
        assert "https://push.example/aaron" not in eps
        import json
        body = json.loads([d for e, d in sent if e.endswith("dad")][0])["body"]
        assert body.startswith("Aaron is taking steam at ")


def test_not_configured_without_harvia_login(monkeypatch):
    monkeypatch.setenv("SAUNA_PIN", "2468")
    monkeypatch.setenv("SAUNA_USERS", "")
    monkeypatch.setenv("SAUNA_MOCK", "0")
    monkeypatch.delenv("HARVIA_USER", raising=False)
    monkeypatch.delenv("HARVIA_PASS", raising=False)
    monkeypatch.setenv("HARVIA_BACKEND", "classic")
    app = main.create_app(settings=main.Settings())
    with TestClient(app) as c:
        h = c.get("/health").json()
        assert h["ok"] is True and h["harvia_login_set"] is False and h["backend"] == "classic"
        assert c.get("/").status_code == 200
        login(c)
        r = c.get("/api/status")
        assert r.status_code == 503 and "Not set up yet" in r.json()["error"]
        assert app.state.client.prefer == "classic"


def test_no_pin_reports_unconfigured(monkeypatch):
    monkeypatch.setenv("SAUNA_PIN", "")
    monkeypatch.setenv("SAUNA_USERS", "")
    app = main.create_app(client=FakeSauna(), store=MemStore(), settings=main.Settings())
    with TestClient(app) as c:
        assert c.get("/api/me").json()["configured"] is False
        r = c.post("/api/login", json={"pin": "1234"})
        assert r.status_code == 503 and "No PIN" in r.json()["error"]


def _lockout_setup(monkeypatch, admin=None):
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    if admin:
        monkeypatch.setenv("SAUNA_ADMIN_NAME", admin)
    else:
        monkeypatch.delenv("SAUNA_ADMIN_NAME", raising=False)
    app, fake, store = make(monkeypatch)
    sent = []
    import pywebpush

    def fake_webpush(subscription_info, data, **kw):
        sent.append((subscription_info["endpoint"], json.loads(data)["body"]))
    monkeypatch.setattr(pywebpush, "webpush", fake_webpush)
    return app, store, sent


def _sub(store, ep, name):
    store.items[ep] = {"endpoint": ep, "keys": {"p256dh": "x", "auth": "y"}, "_name": name, "_device": ep}


import json

IPHONE = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"}


def test_phone_lockout_alerts_aaron_only(monkeypatch):
    app, store, sent = _lockout_setup(monkeypatch)
    _sub(store, "https://push.example/aaron", "Aaron")
    _sub(store, "https://push.example/dad", "Dad")
    with TestClient(app) as c:
        for i in range(4):
            assert c.post("/api/login", json={"pin": "0000"}, headers=IPHONE).status_code == 401
        assert sent == []
        assert c.post("/api/login", json={"pin": "0000"}, headers=IPHONE).status_code == 401
        time.sleep(0.2)
        assert [e for e, _ in sent] == ["https://push.example/aaron"]
        body = sent[0][1]
        assert body.startswith("Sauna page: a phone was locked out after 5 wrong PINs (")
        assert "iPhone" in body and "." not in body.split("(")[0]
        # more tries while locked: throttled, still one alert
        for _ in range(3):
            assert c.post("/api/login", json={"pin": "0000"}, headers=IPHONE).status_code == 429
        time.sleep(0.2)
        assert len(sent) == 1


def test_global_lockout_alerts_admin_name(monkeypatch):
    app, store, sent = _lockout_setup(monkeypatch, admin="Dad")
    _sub(store, "https://push.example/aaron", "Aaron")
    _sub(store, "https://push.example/dad", "dad")
    with TestClient(app) as c:
        codes = []
        for i in range(30):
            codes.append(c.post("/api/login", json={"pin": "0000"},
                                headers={"CF-Connecting-IP": f"10.0.0.{i}",
                                         "User-Agent": "Mozilla/5.0 (Linux; Android 14)"}).status_code)
        time.sleep(0.3)
        assert codes[-1] == 401
        bodies = [b for _, b in sent]
        eps = {e for e, _ in sent}
        assert eps == {"https://push.example/dad"}
        assert any("locked for everyone after 30 wrong PINs" in b and "Android" in b for b in bodies)
        # phone lockouts happened too (each IP fails once, so none) -> only global
        assert all("locked out after 5" not in b for b in bodies)


def test_phrase_mode_loose_compare(monkeypatch):
    monkeypatch.setenv("SAUNA_PROMPT", 'Finish the phrase: "Grandpa always said, never trust a ___"')
    app, _, _ = make(monkeypatch, pin="Skinny Cook")
    with TestClient(app) as c:
        me = c.get("/api/me").json()
        assert me["prompt"].startswith("Finish the phrase")
        assert "Skinny" not in str(me)
        for ans in ("skinny cook", "  Skinny   COOK ", "SKINNY COOK"):
            assert c.post("/api/login", json={"pin": ans}).status_code == 200, ans
        assert c.post("/api/login", json={"pin": "fat cook"}).status_code == 401


def test_phrase_mode_lockout_alert(monkeypatch):
    monkeypatch.setenv("SAUNA_PROMPT", "Finish the phrase")
    app, store, sent = _lockout_setup(monkeypatch)
    _sub(store, "https://push.example/aaron", "Aaron")
    with TestClient(app) as c:
        for _ in range(5):
            c.post("/api/login", json={"pin": "nope"}, headers=IPHONE)
        time.sleep(0.2)
        assert len(sent) == 1 and sent[0][0].endswith("aaron")
        assert app.state.settings.prompt
        assert c.post("/api/login", json={"pin": "2468"}).status_code == 429


def test_no_prompt_keeps_pin_mode(monkeypatch):
    monkeypatch.delenv("SAUNA_PROMPT", raising=False)
    app, _, _ = make(monkeypatch)
    with TestClient(app) as c:
        assert c.get("/api/me").json()["prompt"] == ""
        html = c.get("/").text
        assert "eyeBtn" in html and "Enter the PIN" in html
