"""Clients for Harvia's clouds.

Two unofficial APIs, both used by the phone apps:

* "xenio"  - classic MyHarvia / MyHarvia for Xenio (Xenio WiFi panels).
             AWS Cognito sign-in (eu-west-1) + AWS AppSync GraphQL.
             Documented by github.com/RubenHarms/ha-harvia-xenio-wifi and
             github.com/WiesiDeluxe/ha-harvia-sauna.
* "fenix"  - MyHarvia 2 (Fenix panels), harvia.io.
             REST login POST /auth/token, REST device calls.
             Documented by github.com/WiesiDeluxe/ha-harvia-sauna (api_harviaio.py).

All temperatures in the API are whole degrees Celsius.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("sauna.harvia")

XENIO_BASE = "https://prod.myharvia-cloud.net"
XENIO_REGION = "eu-west-1"
FENIX_ENDPOINTS = "https://api.harvia.io/endpoints"

STATUS_BIT_DOOR = 1 << 1  # Xenio statusCodes bit 1: safety circuit / door open

_CREDENTIAL_ERRORS = {
    "NotAuthorizedException": "rejected",
    "UserNotFoundException": "rejected",
    "UserNotConfirmedException": "unconfirmed",
    "PasswordResetRequiredException": "reset_required",
}


class HarviaError(Exception):
    """Cloud unreachable or unexpected answer."""


class HarviaAuthError(HarviaError):
    """Username or password rejected."""

    def __init__(self, msg: str, reason: str = "rejected") -> None:
        super().__init__(msg)
        self.reason = reason  # rejected | unconfirmed | reset_required | mfa | new_password


class HarviaNoDevicesError(HarviaError):
    """Signed in fine, but this cloud account has no sauna."""


@dataclass
class SaunaState:
    device_id: str
    name: str = "Sauna"
    on: bool = False
    current_c: float | None = None
    target_c: int | None = None
    remaining_min: float | None = None  # minutes left in the session (until auto-off)
    on_time_min: float | None = None  # configured session length, minutes
    door_open: bool | None = None
    backend: str = ""
    raw: dict = field(default_factory=dict)


def _num(v: Any) -> float | None:
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _bool(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "on", "yes")
    return bool(v)


def _maybe_json(v: Any) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v:
        try:
            d = json.loads(v)
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}
    return {}


# --------------------------------------------------------------------------
# Classic MyHarvia (Xenio WiFi)
# --------------------------------------------------------------------------
class XenioClient:
    backend = "xenio"

    Q_TREE = "query Query {\n  getDeviceTree\n}\n"
    Q_STATE = (
        "query Query($deviceId: ID!) {\n  getDeviceState(deviceId: $deviceId) {\n"
        "    desired\n    reported\n    timestamp\n    __typename\n  }\n}\n"
    )
    Q_LATEST = (
        "query Query($deviceId: String!) {\n  getLatestData(deviceId: $deviceId) {\n"
        "    deviceId\n    timestamp\n    sessionId\n    type\n    data\n    __typename\n  }\n}\n"
    )
    M_STATE = (
        "mutation Mutation($deviceId: ID!, $state: AWSJSON!, $getFullState: Boolean) {\n"
        "  requestStateChange(deviceId: $deviceId, state: $state, getFullState: $getFullState)\n}\n"
    )

    def __init__(self, username: str, password: str, http: httpx.AsyncClient):
        self._user = username
        self._pass = password
        self._http = http
        self._endpoints: dict | None = None
        self._cognito = None
        self._lock = asyncio.Lock()

    async def _get_endpoints(self) -> dict:
        if self._endpoints is None:
            eps = {}
            for name in ("users", "device", "data"):
                r = await self._http.get(f"{XENIO_BASE}/{name}/endpoint")
                r.raise_for_status()
                eps[name] = r.json()
            self._endpoints = eps
        return self._endpoints

    def _login_sync(self, eps: dict) -> None:
        from botocore.exceptions import ClientError
        from pycognito import Cognito
        from pycognito.exceptions import ForceChangePasswordException, MFAChallengeException

        if self._cognito is None:
            u = eps["users"]
            self._cognito = Cognito(
                u["userPoolId"], u["clientId"], username=self._user, user_pool_region=XENIO_REGION
            )
        try:
            if self._cognito.id_token:
                self._cognito.check_token(renew=True)
            else:
                self._cognito.authenticate(password=self._pass)
        except ForceChangePasswordException as e:
            log.warning("xenio login: Cognito requires a new password")
            raise HarviaAuthError("MyHarvia wants a new password", "new_password") from e
        except MFAChallengeException as e:
            log.warning("xenio login: Cognito requires MFA")
            raise HarviaAuthError("MyHarvia requires MFA", "mfa") from e
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            # Emails are often stored lowercase; retry once with a lowercase username.
            if code in ("UserNotFoundException", "NotAuthorizedException") and self._user != self._user.lower():
                log.info("xenio login: Cognito %s, retrying with lowercase email", code)
                u = eps["users"]
                self._cognito = Cognito(
                    u["userPoolId"], u["clientId"], username=self._user.lower(), user_pool_region=XENIO_REGION
                )
                try:
                    self._cognito.authenticate(password=self._pass)
                    log.info("xenio login ok with lowercase email")
                    return
                except ClientError as e2:
                    e, code = e2, e2.response.get("Error", {}).get("Code", "")
            if code in _CREDENTIAL_ERRORS:
                log.warning("xenio login rejected by Cognito: %s", code)
                raise HarviaAuthError("MyHarvia login rejected", _CREDENTIAL_ERRORS[code]) from e
            log.warning("xenio login failed: Cognito %s", code)
            raise HarviaError(f"Cognito error {code}") from e


    async def _id_token(self) -> str:
        async with self._lock:
            eps = await self._get_endpoints()
            await asyncio.to_thread(self._login_sync, eps)
            return self._cognito.id_token

    async def _gql(self, service: str, body: dict) -> dict:
        eps = await self._get_endpoints()
        url = eps[service]["endpoint"]
        for attempt in (0, 1):
            token = await self._id_token()
            r = await self._http.post(url, json=body, headers={"authorization": token})
            if r.status_code in (401, 403) and attempt == 0:
                if self._cognito is not None:
                    self._cognito.id_token = None
                continue
            if r.status_code >= 400:
                raise HarviaError(f"GraphQL HTTP {r.status_code}")
            data = r.json()
            if data.get("errors"):
                raise HarviaError("GraphQL error: " + json.dumps(data["errors"])[:300])
            return data.get("data") or {}
        raise HarviaAuthError("GraphQL rejected the token")

    async def list_devices(self) -> list[str]:
        data = await self._gql("device", {"operationName": "Query", "variables": {}, "query": self.Q_TREE})
        tree = data.get("getDeviceTree")
        tree = json.loads(tree) if isinstance(tree, str) else tree
        ids: list[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, list):
                for n in node:
                    walk(n)
            elif isinstance(node, dict):
                name = (node.get("i") or {}).get("name") if isinstance(node.get("i"), dict) else None
                if isinstance(name, str) and name and not node.get("c") and name not in ids:
                    # leaves are devices; groups have children in "c"
                    ids.append(name)
                walk(node.get("c"))

        walk(tree)
        return ids

    async def get_state(self, device_id: str) -> SaunaState:
        st = await self._gql(
            "device", {"operationName": "Query", "variables": {"deviceId": device_id}, "query": self.Q_STATE}
        )
        reported = _maybe_json((st.get("getDeviceState") or {}).get("reported"))
        latest: dict = {}
        try:
            ld = await self._gql(
                "data", {"operationName": "Query", "variables": {"deviceId": device_id}, "query": self.Q_LATEST}
            )
            latest = _maybe_json((ld.get("getLatestData") or {}).get("data"))
        except HarviaError as e:
            log.warning("latest data unavailable: %s", e)

        merged = {**reported, **latest}
        on = _bool(reported.get("active")) if "active" in reported else _bool(latest.get("heatOn"))
        door = None
        if reported.get("statusCodes") is not None:
            try:
                door = bool(int(reported["statusCodes"]) & STATUS_BIT_DOOR)
            except (TypeError, ValueError):
                door = None
        target = _num(reported.get("targetTemp"))
        if target is None:
            target = _num(latest.get("targetTemp"))
        return SaunaState(
            device_id=device_id,
            name=str(reported.get("displayName") or "Sauna"),
            on=on,
            current_c=_num(latest.get("temperature")),
            target_c=int(target) if target is not None else None,
            remaining_min=_num(latest.get("remainingTime")),
            on_time_min=_num(reported.get("onTime")),
            door_open=door,
            backend=self.backend,
            raw=merged,
        )

    async def set_active(self, device_id: str, on: bool) -> None:
        await self._mutate(device_id, {"active": 1 if on else 0})

    async def set_target_c(self, device_id: str, temp_c: int) -> None:
        await self._mutate(device_id, {"targetTemp": int(temp_c)})

    async def _mutate(self, device_id: str, payload: dict) -> None:
        await self._gql(
            "device",
            {
                "operationName": "Mutation",
                "variables": {
                    "deviceId": device_id,
                    "state": json.dumps(payload),
                    "getFullState": False,
                },
                "query": self.M_STATE,
            },
        )


# --------------------------------------------------------------------------
# MyHarvia 2 (Fenix, harvia.io)
# --------------------------------------------------------------------------
class FenixClient:
    backend = "fenix"

    def __init__(self, username: str, password: str, http: httpx.AsyncClient):
        self._user = username
        self._pass = password
        self._http = http
        self._endpoints: dict | None = None
        self._id_token: str | None = None
        self._refresh: str | None = None
        self._expires = 0.0
        self._lock = asyncio.Lock()

    async def _eps(self) -> dict:
        if self._endpoints is None:
            r = await self._http.get(FENIX_ENDPOINTS)
            r.raise_for_status()
            self._endpoints = r.json().get("endpoints", {})
        return self._endpoints

    def _rest_base(self, service: str) -> str:
        base = ((self._endpoints or {}).get("RestApi", {}).get(service) or {}).get("https")
        if not base:
            raise HarviaError(f"No REST base for {service}")
        return base.rstrip("/")

    def _store(self, data: dict) -> None:
        self._id_token = data.get("idToken")
        self._refresh = data.get("refreshToken") or self._refresh
        self._expires = time.time() + max(int(data.get("expiresIn", 3600)) - 60, 60)

    async def _login(self) -> None:
        await self._eps()
        r = await self._http.post(
            f"{self._rest_base('generics')}/auth/token",
            json={"username": self._user, "password": self._pass},
        )
        if r.status_code in (400, 401, 403, 404):
            log.warning("harvia.io login rejected: HTTP %s", r.status_code)
            raise HarviaAuthError("MyHarvia 2 login rejected")
        if r.status_code >= 400:
            raise HarviaError(f"Login HTTP {r.status_code}")
        self._store(r.json())
        if not self._id_token:
            raise HarviaError("Login returned no token")

    async def _token(self) -> str:
        async with self._lock:
            if self._id_token and time.time() < self._expires:
                return self._id_token
            if self._refresh:
                try:
                    r = await self._http.post(
                        f"{self._rest_base('generics')}/auth/refresh",
                        json={"refreshToken": self._refresh, "email": self._user},
                    )
                    if r.status_code < 400:
                        self._store(r.json())
                        if self._id_token:
                            return self._id_token
                except httpx.HTTPError:
                    pass
                self._refresh = None
            await self._login()
            return self._id_token  # type: ignore[return-value]

    async def _req(self, service: str, method: str, path: str, **kw) -> Any:
        await self._eps()
        url = self._rest_base(service) + path
        for attempt in (0, 1):
            token = await self._token()
            r = await self._http.request(
                method, url, headers={"Authorization": f"Bearer {token}"}, **kw
            )
            if r.status_code in (401, 403) and attempt == 0:
                self._id_token = None
                continue
            if r.status_code >= 400:
                raise HarviaError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
            return r.json() if r.text else {}
        raise HarviaAuthError("Token rejected")

    async def list_devices(self) -> list[str]:
        data = await self._req("device", "GET", "/devices", params={"maxResults": 100})
        ids: list[str] = []

        def walk(v: Any) -> None:
            if isinstance(v, list):
                for x in v:
                    walk(x)
            elif isinstance(v, dict):
                did = v.get("deviceId") or v.get("id")
                if isinstance(did, str) and did not in ids and not any(
                    isinstance(v.get(k), (list, dict)) for k in ("devices", "items")
                ):
                    ids.append(did)
                for k in ("devices", "items", "data"):
                    if k in v:
                        walk(v[k])

        walk(data)
        return ids

    async def get_state(self, device_id: str) -> SaunaState:
        st = await self._req(
            "device", "GET", "/devices/state", params={"deviceId": device_id, "subId": "C1"}
        )
        state = st.get("state") if isinstance(st.get("state"), dict) else st
        tele: dict = {}
        try:
            t = await self._req(
                "data", "GET", "/data/latest-data", params={"deviceId": device_id, "cabinId": "C1"}
            )
            tele = t.get("data") if isinstance(t.get("data"), dict) else t
            tele = _maybe_json(tele) if isinstance(tele, str) else (tele or {})
        except HarviaError as e:
            log.warning("telemetry unavailable: %s", e)

        heater = state.get("heater")
        if isinstance(heater, dict) and heater.get("on") is not None:
            on = _bool(heater.get("on"))
        elif "active" in state:
            on = _bool(state.get("active"))
        else:
            on = _bool(tele.get("heatOn"))
        # A scheduled start that is still waiting reports heater on; saunaStatus 5 = waiting.
        if state.get("saunaStatus") == 5:
            on = False

        target = _num(tele.get("targetTemp"))
        if target is None:
            target = _num(state.get("targetTemp"))
        cur = _num(tele.get("temperature"))
        if cur is None:
            cur = _num(tele.get("temp"))
        remaining = _num(tele.get("remainingTime"))
        if remaining is None:
            remaining = _num(tele.get("autoOffTime"))
        door = None
        for k in ("doorOpen", "door", "doorState"):
            if k in state:
                door = _bool(state[k])
                break
        return SaunaState(
            device_id=device_id,
            name=str(state.get("displayName") or "Sauna"),
            on=on,
            current_c=cur,
            target_c=int(target) if target is not None else None,
            remaining_min=remaining,
            on_time_min=_num(state.get("onTime")),
            door_open=door,
            backend=self.backend,
            raw={**state, **tele},
        )

    async def set_active(self, device_id: str, on: bool) -> None:
        await self._req(
            "device",
            "POST",
            "/devices/command",
            json={
                "deviceId": device_id,
                "cabin": {"id": "C1"},
                "command": {"type": "SAUNA", "state": "on" if on else "off"},
            },
        )

    async def set_target_c(self, device_id: str, temp_c: int) -> None:
        await self._req(
            "device",
            "PATCH",
            "/devices/target",
            json={"deviceId": device_id, "cabin": {"id": "C1"}, "temperature": int(temp_c)},
        )


# --------------------------------------------------------------------------
# Auto-detect + mock
# --------------------------------------------------------------------------
class AutoClient:
    """Try the classic MyHarvia cloud first, then MyHarvia 2 (harvia.io)."""

    def __init__(self, username: str, password: str, http: httpx.AsyncClient, prefer: str = "auto"):
        self.prefer = prefer
        order = {
            "xenio": [XenioClient, FenixClient],
            "classic": [XenioClient, FenixClient],  # "MyHarvia for Xenio", harvia.io as fallback
            "fenix": [FenixClient],
        }.get(prefer, [XenioClient, FenixClient])
        self._candidates = [c(username, password, http) for c in order]
        self.inner = None

    @property
    def backend(self) -> str:
        return self.inner.backend if self.inner else "auto"

    async def list_devices(self) -> list[str]:
        if self.inner:
            return await self.inner.list_devices()
        errors: list[str] = []
        reasons: list[str] = []
        unreachable = False
        signed_in_no_devices = False
        for c in self._candidates:
            try:
                ids = await c.list_devices()
                if not ids:
                    signed_in_no_devices = True
                    errors.append(f"{c.backend}: signed in, no sauna on this account")
                    log.info("%s: signed in but no sauna found, trying next", c.backend)
                    continue
                self.inner = c
                log.info("Using Harvia backend %s (%d device(s))", c.backend, len(ids))
                return ids
            except HarviaAuthError as e:
                reasons.append(getattr(e, "reason", "rejected"))
                errors.append(f"{c.backend}: {e}")
            except (HarviaError, httpx.HTTPError) as e:
                unreachable = True
                errors.append(f"{c.backend}: {type(e).__name__}: {e}")
        log.warning("Harvia connect failed: %s", "; ".join(errors))
        if signed_in_no_devices and not unreachable:
            raise HarviaNoDevicesError("; ".join(errors))
        if reasons and not unreachable:
            special = [r for r in reasons if r != "rejected"]
            raise HarviaAuthError("; ".join(errors), special[0] if special else "rejected")
        raise HarviaError("; ".join(errors) or "No backend")

    def _need(self):
        if not self.inner:
            raise HarviaError("Not connected yet")
        return self.inner

    async def get_state(self, device_id: str) -> SaunaState:
        if not self.inner:
            await self.list_devices()
        return await self._need().get_state(device_id)

    async def set_active(self, device_id: str, on: bool) -> None:
        if not self.inner:
            await self.list_devices()
        await self._need().set_active(device_id, on)

    async def set_target_c(self, device_id: str, temp_c: int) -> None:
        if not self.inner:
            await self.list_devices()
        await self._need().set_target_c(device_id, temp_c)


class MockClient:
    """Fake sauna for tests and local preview (SAUNA_MOCK=1). Never talks to Harvia."""

    backend = "mock"

    def __init__(self, speed: float = 60.0):
        self.speed = speed  # simulated seconds per real second (60 = 1 min per second)
        self.on = False
        self.current = 21.0
        self.target = 77
        self.started: float | None = None
        self.session_min = 60.0
        self.calls: list[tuple] = []
        self.fail = False

    def _tick(self) -> None:
        now = time.time()
        last = getattr(self, "_last", now)
        dt_min = (now - last) * self.speed / 60.0
        self._last = now
        if self.on:
            self.current = min(self.target + 2, self.current + 1.0 * dt_min)
            if self.started and (now - self.started) * self.speed / 60.0 >= self.session_min:
                self.on = False
        else:
            self.current = max(21.0, self.current - 0.3 * dt_min)

    async def list_devices(self) -> list[str]:
        return ["mock-sauna"]

    async def get_state(self, device_id: str) -> SaunaState:
        if self.fail:
            raise HarviaError("mock failure")
        self._tick()
        remaining = None
        if self.on and self.started:
            remaining = max(0.0, self.session_min - (time.time() - self.started) * self.speed / 60.0)
        return SaunaState(
            device_id=device_id,
            name="Sauna (demo)",
            on=self.on,
            current_c=round(self.current, 1),
            target_c=self.target,
            remaining_min=remaining,
            on_time_min=self.session_min,
            backend=self.backend,
        )

    async def set_active(self, device_id: str, on: bool) -> None:
        self._tick()
        self.calls.append(("active", on))
        if on and not self.on:
            self.started = time.time()
        self.on = on

    async def set_target_c(self, device_id: str, temp_c: int) -> None:
        self.calls.append(("target", temp_c))
        self.target = int(temp_c)
