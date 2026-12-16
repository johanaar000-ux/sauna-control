import json
import os

os.environ["SAUNA_NO_AUTOAPP"] = "1"

import httpx
import pytest

from app.harvia import FenixClient, HarviaError, XenioClient

DEV = "e0b84f32-9eb0-4add-aad5-8d50886b3a66"


def xenio_transport(calls):
    reported = {"active": 1, "light": 0, "fan": 0, "targetTemp": 77, "onTime": 60,
                "displayName": "Sauna", "statusCodes": 0, "deviceId": DEV}
    latest = {"targetTemp": 77, "remainingTime": 42, "temperature": 70, "heatOn": True}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/endpoint"):
            svc = url.split("/")[-2]
            return httpx.Response(200, json={"endpoint": f"https://gql.example/{svc}", "userPoolId": "p", "clientId": "c"})
        body = json.loads(req.content)
        calls.append((url, req.headers.get("authorization"), body))
        q = body["query"]
        if "getDeviceTree" in q:
            tree = [{"i": {"name": "org"}, "c": [{"i": {"name": DEV}}]}]
            return httpx.Response(200, json={"data": {"getDeviceTree": json.dumps(tree)}})
        if "getDeviceState" in q:
            return httpx.Response(200, json={"data": {"getDeviceState": {"reported": json.dumps(reported)}}})
        if "getLatestData" in q:
            return httpx.Response(200, json={"data": {"getLatestData": {"data": json.dumps(latest)}}})
        if "requestStateChange" in q:
            return httpx.Response(200, json={"data": {"requestStateChange": "ok"}})
        return httpx.Response(400)
    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_xenio_reads_and_writes():
    calls = []
    async with httpx.AsyncClient(transport=xenio_transport(calls)) as http:
        c = XenioClient("u", "p", http)
        async def tok(): return "IDTOKEN"
        c._id_token = tok
        ids = await c.list_devices()
        assert ids == [DEV]
        s = await c.get_state(DEV)
        assert s.on is True and s.current_c == 70 and s.target_c == 77
        assert s.remaining_min == 42 and s.on_time_min == 60 and s.door_open is False
        await c.set_active(DEV, False)
        await c.set_target_c(DEV, 80)
    muts = [b for _, _, b in calls if "requestStateChange" in b["query"]]
    assert json.loads(muts[0]["variables"]["state"]) == {"active": 0}
    assert json.loads(muts[1]["variables"]["state"]) == {"targetTemp": 80}
    assert all(auth == "IDTOKEN" for _, auth, _ in calls)


def fenix_transport(calls):
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        calls.append((req.method, url, req.headers.get("authorization"), req.content.decode() if req.content else ""))
        if url == "https://api.harvia.io/endpoints":
            return httpx.Response(200, json={"endpoints": {"RestApi": {
                "generics": {"https": "https://gen.example"},
                "device": {"https": "https://dev.example"},
                "data": {"https": "https://data.example"}}}})
        if url.endswith("/auth/token"):
            body = json.loads(req.content)
            if body["password"] != "good":
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"idToken": "FTOK", "refreshToken": "R", "expiresIn": 3600})
        if "/devices/state" in url:
            return httpx.Response(200, json={"state": {"heater": {"on": 1}, "targetTemp": 77, "displayName": "Sauna"},
                                             "connectionState": {"connected": True}})
        if "/data/latest-data" in url:
            return httpx.Response(200, json={"temp": 70, "autoOffTime": 30, "targetTemp": 77})
        if url.startswith("https://dev.example/devices?"):
            return httpx.Response(200, json={"devices": [{"deviceId": "FENIX1", "type": "Fenix"}]})
        return httpx.Response(200, json={})
    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_fenix_reads_and_writes():
    calls = []
    async with httpx.AsyncClient(transport=fenix_transport(calls)) as http:
        c = FenixClient("u", "good", http)
        ids = await c.list_devices()
        assert ids == ["FENIX1"]
        s = await c.get_state("FENIX1")
        assert s.on is True and s.current_c == 70 and s.target_c == 77 and s.remaining_min == 30
        await c.set_active("FENIX1", True)
        await c.set_target_c("FENIX1", 80)
    posts = [x for x in calls if x[1].endswith("/devices/command")]
    assert json.loads(posts[0][3])["command"] == {"type": "SAUNA", "state": "on"}
    patch = [x for x in calls if x[1].endswith("/devices/target")]
    assert json.loads(patch[0][3])["temperature"] == 80
    assert all(x[2] == "Bearer FTOK" for x in calls if x[2])


@pytest.mark.asyncio
async def test_fenix_bad_login():
    from app.harvia import HarviaAuthError
    async with httpx.AsyncClient(transport=fenix_transport([])) as http:
        c = FenixClient("u", "bad", http)
        with pytest.raises(HarviaAuthError):
            await c.list_devices()
