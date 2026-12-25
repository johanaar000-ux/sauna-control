"""GET /logout and GET /switch clear the session so anyone can get back to sign-in."""
from fastapi.testclient import TestClient

from tests.test_app import H, login, make


def test_logout_and_switch_clear_cookies(monkeypatch):
    monkeypatch.setenv("SAUNA_GIFT_REVEAL", "2099-01-01T00:00:00-08:00")
    for path in ("/logout", "/switch"):
        app, _, _ = make(monkeypatch)
        with TestClient(app) as c:
            login(c)
            c.post("/api/name", json={"name": "Dad"}, headers=H)
            assert "/static/legacy/style.css" in c.get("/").text
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303
            assert r.headers["location"] == "/"
            assert r.headers["cache-control"] == "no-store"
            cookies = r.headers.get_list("set-cookie")
            assert any(x.startswith("sauna_session=") and "Max-Age=0" in x for x in cookies), cookies
            assert any(x.startswith("sauna_ui=") and "Max-Age=0" in x for x in cookies), cookies
            assert c.get("/api/me").json()["signed_in"] is False
            assert c.get("/").status_code == 200
            # Signing back in as Aaron gets the new app.
            login(c)
            assert c.post("/api/name", json={"name": "Aaron"}, headers=H).json()["ui"] == "new"
