import os

os.environ["SAUNA_NO_AUTOAPP"] = "1"

import pytest
from fastapi.testclient import TestClient

from app import main
from app.harvia import AutoClient, HarviaAuthError, HarviaError, HarviaNoDevicesError, SaunaState


class Stub:
    def __init__(self, backend, result):
        self.backend = backend
        self.result = result
        self.calls = 0

    async def list_devices(self):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def get_state(self, d):
        return SaunaState(device_id=d, on=False, current_c=20, target_c=77, backend=self.backend)


def auto_with(monkeypatch, classic, fenix):
    import app.harvia as h
    made = {"xenio": classic, "fenix": fenix}
    monkeypatch.setattr(h, "XenioClient", lambda u, p, http: made["xenio"])
    monkeypatch.setattr(h, "FenixClient", lambda u, p, http: made["fenix"])
    return AutoClient("u", "p", None, "classic")


@pytest.mark.asyncio
async def test_classic_auth_fail_falls_back_to_harviaio(monkeypatch):
    c = auto_with(monkeypatch, Stub("xenio", HarviaAuthError("no")), Stub("fenix", ["F1"]))
    assert await c.list_devices() == ["F1"]
    assert c.backend == "fenix"


@pytest.mark.asyncio
async def test_classic_no_devices_falls_back(monkeypatch):
    c = auto_with(monkeypatch, Stub("xenio", []), Stub("fenix", ["F1"]))
    assert await c.list_devices() == ["F1"]


@pytest.mark.asyncio
async def test_both_reject_is_auth_error(monkeypatch):
    c = auto_with(monkeypatch, Stub("xenio", HarviaAuthError("no")), Stub("fenix", HarviaAuthError("no")))
    with pytest.raises(HarviaAuthError) as ei:
        await c.list_devices()
    assert ei.value.reason == "rejected"


@pytest.mark.asyncio
async def test_unreachable_is_not_auth_error(monkeypatch):
    c = auto_with(monkeypatch, Stub("xenio", HarviaError("down")), Stub("fenix", HarviaAuthError("no")))
    with pytest.raises(HarviaError) as ei:
        await c.list_devices()
    assert not isinstance(ei.value, HarviaAuthError)


class Failing:
    backend = "x"
    def __init__(self, exc): self.exc = exc
    async def list_devices(self): raise self.exc


def _status_error(monkeypatch, exc):
    monkeypatch.setenv("SAUNA_PIN", "2468")
    monkeypatch.setenv("SAUNA_USERS", "")
    monkeypatch.setenv("HARVIA_USER", "u")
    monkeypatch.setenv("HARVIA_PASS", "p")
    monkeypatch.setenv("SAUNA_MOCK", "0")
    app = main.create_app(client=Failing(exc), settings=main.Settings())
    with TestClient(app) as c:
        c.post("/api/login", json={"pin": "2468"})
        r = c.get("/api/status")
        return r.status_code, r.json()["error"]


def test_error_messages(monkeypatch):
    assert _status_error(monkeypatch, HarviaAuthError("x")) == (502, "MyHarvia said the email or password is wrong.")
    assert _status_error(monkeypatch, HarviaError("x"))[1] == "Couldn't reach Harvia. Try again in a moment."
    assert "no sauna" in _status_error(monkeypatch, HarviaNoDevicesError("x"))[1]
    assert "confirmed" in _status_error(monkeypatch, HarviaAuthError("x", "unconfirmed"))[1]
