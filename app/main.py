"""Sauna control web app: shared PIN-protected page for Aaron's family.

Env vars (never hard-code secrets):
  HARVIA_USER, HARVIA_PASS   MyHarvia login (Aaron pastes these into Render himself)
  SAUNA_PIN                  shared PIN for the page (or SAUNA_USERS for per-person PINs)
  SAUNA_USERS                optional JSON {"Aaron": "1234", "Dad": "5678", "Brother": "9012"}
  SAUNA_NAMES                optional names for the "Who are you?" pick, default "Aaron,Dad,Brother"
  HARVIA_BACKEND             auto (default) | xenio | fenix
  HARVIA_DEVICE_ID           optional, if the account has more than one sauna
  SAUNA_SESSION_MINUTES      heat-up session length, default 60
  SAUNA_MIN_TEMP_F / SAUNA_MAX_TEMP_F   wheel limits, default 104 / 230 (40-110 C, the range the Home Assistant integrations use)
  SAUNA_TZ                   time zone for push text, default America/Los_Angeles
  VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT   Web Push keys (optional; push off if missing)
  SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_TABLE  optional storage for push subscriptions
  SAUNA_MOCK=1               demo mode with a fake sauna (no Harvia calls)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .harvia import (
    AutoClient,
    HarviaAuthError,
    HarviaError,
    HarviaNoDevicesError,
    MockClient,
    SaunaState,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("sauna")

STATIC = Path(__file__).parent / "static"
SESSION_DAYS = 90
COOKIE = "sauna_session"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def c_to_f(c: float | None) -> int | None:
    return None if c is None else int(round(c * 9 / 5 + 32))


def f_to_c(f: float) -> int:
    return int(round((f - 32) * 5 / 9))


class Settings:
    def __init__(self) -> None:
        self.mock = _env("SAUNA_MOCK") == "1"
        self.harvia_user = _env("HARVIA_USER")
        self.harvia_pass = _env("HARVIA_PASS")
        self.backend = _env("HARVIA_BACKEND", "auto").lower()
        self.device_id = _env("HARVIA_DEVICE_ID")
        self.pin = _env("SAUNA_PIN")
        self.prompt = _env("SAUNA_PROMPT")  # phrase mode: SAUNA_PIN holds the answer
        self.users: dict[str, str] = {}
        raw_users = _env("SAUNA_USERS")
        if raw_users:
            try:
                d = json.loads(raw_users)
                self.users = {str(k): str(v) for k, v in d.items() if str(v)}
            except ValueError:
                log.error("SAUNA_USERS is not valid JSON; ignoring it")
        self.names = [n.strip() for n in _env("SAUNA_NAMES", "Aaron,Dad,Brother").split(",") if n.strip()]
        self.admin_name = _env("SAUNA_ADMIN_NAME", "Aaron")
        if self.users:
            self.names = list(self.users.keys())
        self.session_min = float(_env("SAUNA_SESSION_MINUTES", "60"))
        self.min_f = int(_env("SAUNA_MIN_TEMP_F", "104"))
        self.max_f = int(_env("SAUNA_MAX_TEMP_F", "230"))
        self.tz = _env("SAUNA_TZ", "America/Los_Angeles")
        self.vapid_public = _env("VAPID_PUBLIC_KEY")
        self.vapid_private = _env("VAPID_PRIVATE_KEY")
        self.vapid_subject = _env("VAPID_SUBJECT", "mailto:admin@example.com")
        self.supabase_url = _env("SUPABASE_URL").rstrip("/")
        self.supabase_key = _env("SUPABASE_SERVICE_KEY")
        self.supabase_table = _env("SUPABASE_TABLE", "sauna_push_subscriptions")
        secret_seed = _env("SAUNA_SECRET") or (self.pin + json.dumps(self.users, sort_keys=True) + "sauna-v1")
        self.secret = hashlib.sha256(secret_seed.encode()).hexdigest()

    @property
    def push_enabled(self) -> bool:
        return bool(self.vapid_public and self.vapid_private)

    @property
    def configured(self) -> bool:
        return bool(self.pin or self.users)

    @property
    def harvia_configured(self) -> bool:
        return self.mock or bool(self.harvia_user and self.harvia_pass)


# ---------------------------------------------------------------- PIN rate limiting
class PinLimiter:
    """Per-IP and global limits on wrong PINs."""

    def __init__(self, per_ip: int = 5, window: float = 900, global_max: int = 30) -> None:
        self.per_ip, self.window, self.global_max = per_ip, window, global_max
        self.fails: dict[str, deque] = defaultdict(deque)
        self.all: deque = deque()

    def _trim(self, q: deque, now: float) -> None:
        while q and now - q[0] > self.window:
            q.popleft()

    def blocked_kind(self, ip: str) -> tuple[int, str | None]:
        """(seconds to wait, 'phone' | 'global' | None)."""
        now = time.time()
        q = self.fails[ip]
        self._trim(q, now)
        self._trim(self.all, now)
        if len(q) >= self.per_ip:
            return int(self.window - (now - q[0])) + 1, "phone"
        if len(self.all) >= self.global_max:
            return int(self.window - (now - self.all[0])) + 1, "global"
        return 0, None

    def blocked(self, ip: str) -> int:
        return self.blocked_kind(ip)[0]

    def fail(self, ip: str) -> None:
        now = time.time()
        self.fails[ip].append(now)
        self.all.append(now)

    def ok(self, ip: str) -> None:
        self.fails.pop(ip, None)


def normalize_answer(v: str) -> str:
    """Phrase answers: ignore case, leading/trailing space and repeated spaces."""
    return " ".join(str(v).split()).casefold()


def client_ip(request: Request) -> str:
    # Render sits behind Cloudflare: CF-Connecting-IP is set by Cloudflare and not client-controlled.
    for h in ("cf-connecting-ip", "true-client-ip"):
        v = request.headers.get(h)
        if v:
            return v.strip()
    return request.client.host if request.client else "?"


# ---------------------------------------------------------------- subscription storage
class MemoryStore:
    kind = "memory"

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    async def all(self) -> list[dict]:
        return list(self.items.values())

    async def put(self, sub: dict) -> None:
        self.items[sub["endpoint"]] = sub

    async def delete(self, endpoint: str) -> None:
        self.items.pop(endpoint, None)


class SupabaseStore:
    """Push subscriptions in one Supabase table (see README for the SQL)."""

    kind = "supabase"

    def __init__(self, url: str, key: str, table: str, http: httpx.AsyncClient) -> None:
        self.base = f"{url}/rest/v1/{table}"
        self.http = http
        self.h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    async def all(self) -> list[dict]:
        r = await self.http.get(self.base, headers=self.h, params={"select": "endpoint,sub,name,device_id"})
        r.raise_for_status()
        out = []
        for row in r.json():
            sub = row.get("sub") or {}
            sub["endpoint"] = row["endpoint"]
            sub["_name"] = row.get("name") or ""
            sub["_device"] = row.get("device_id") or ""
            out.append(sub)
        return out

    async def put(self, sub: dict) -> None:
        row = {
            "endpoint": sub["endpoint"],
            "sub": {k: v for k, v in sub.items() if not k.startswith("_")},
            "name": sub.get("_name", ""),
            "device_id": sub.get("_device", ""),
        }
        r = await self.http.post(
            self.base, headers={**self.h, "Prefer": "resolution=merge-duplicates"}, json=row
        )
        r.raise_for_status()

    async def delete(self, endpoint: str) -> None:
        r = await self.http.delete(self.base, headers=self.h, params={"endpoint": f"eq.{endpoint}"})
        r.raise_for_status()


# ---------------------------------------------------------------- app
def create_app(client: Any = None, store: Any = None, settings: Settings | None = None) -> FastAPI:
    s = settings or Settings()
    app = FastAPI(title="Sauna", docs_url=None, redoc_url=None, openapi_url=None)
    http = httpx.AsyncClient(timeout=20)
    if client is None:
        if s.mock:
            client = MockClient()
        else:
            client = AutoClient(s.harvia_user, s.harvia_pass, http, s.backend)
    if store is None:
        store = (
            SupabaseStore(s.supabase_url, s.supabase_key, s.supabase_table, http)
            if s.supabase_url and s.supabase_key
            else MemoryStore()
        )
    signer = URLSafeTimedSerializer(s.secret, salt="sauna-session")
    limiter = PinLimiter()

    st: dict[str, Any] = {
        "device_id": s.device_id or None,
        "cache": None,  # (time, SaunaState)
        "was_on": None,
        "turned_on_by": None,  # name, when turned on from this page
        "seen_on_since": None,  # server time we first saw it on (fallback only)
        "lock": asyncio.Lock(),
        "cmd_lock": asyncio.Lock(),
    }

    # ---------------- helpers
    def read_session(request: Request) -> dict | None:
        tok = request.cookies.get(COOKIE)
        if not tok:
            return None
        try:
            data = signer.loads(tok, max_age=SESSION_DAYS * 86400)
            return data if isinstance(data, dict) else None
        except BadSignature:
            return None

    def require(request: Request) -> dict:
        sess = read_session(request)
        if not sess:
            raise HTTPException(401, "PIN required")
        if request.method != "GET" and request.headers.get("x-sauna") != "1":
            raise HTTPException(403, "Bad request")
        return sess

    def set_cookie(response: Response, request: Request, data: dict) -> None:
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(
            COOKIE,
            signer.dumps(data),
            max_age=SESSION_DAYS * 86400,
            httponly=True,
            secure=secure,
            samesite="lax",
            path="/",
        )

    async def device_id() -> str:
        if st["device_id"]:
            return st["device_id"]
        ids = await client.list_devices()
        if not ids:
            raise HarviaError("No sauna found on this MyHarvia account")
        st["device_id"] = ids[0]
        return ids[0]

    async def read_state(max_age: float = 4.0) -> SaunaState:
        c = st["cache"]
        if c and time.time() - c[0] < max_age:
            return c[1]
        async with st["lock"]:
            c = st["cache"]
            if c and time.time() - c[0] < max_age:
                return c[1]
            did = await device_id()
            state = await client.get_state(did)
            st["cache"] = (time.time(), state)
            await track_transition(state)
            return state

    def hot_by(state: SaunaState) -> float | None:
        """Epoch seconds when the sauna should be hot. None when off."""
        if not state.on:
            return None
        now = time.time()
        rem, total = state.remaining_min, state.on_time_min
        if rem is not None and total and 0 <= rem <= total + 1:
            # Device countdown: session start = now - (total - remaining). Same for every viewer.
            start = now - max(total - rem, 0) * 60
            return start + s.session_min * 60
        if rem is not None and 0 <= rem <= s.session_min + 1 and not total:
            return now + rem * 60
        if st["seen_on_since"]:
            return st["seen_on_since"] + s.session_min * 60
        return None

    def is_hot(state: SaunaState) -> bool:
        return (
            state.on
            and state.current_c is not None
            and state.target_c is not None
            and state.current_c >= state.target_c
        )

    async def track_transition(state: SaunaState) -> None:
        was = st["was_on"]
        if state.on and not was:
            if st["seen_on_since"] is None:
                st["seen_on_since"] = time.time()
            if was is False and st["turned_on_by"] is None:
                # Turned on somewhere else (panel or MyHarvia app).
                asyncio.create_task(notify(None, hot_by(state), exclude_device=None))
        if not state.on:
            st["seen_on_since"] = None
            st["turned_on_by"] = None
        st["was_on"] = state.on

    def fmt_time(ts: float | None) -> str:
        if ts is None:
            return ""
        d = datetime.fromtimestamp(ts, ZoneInfo(s.tz))
        return d.strftime("%I:%M %p").lstrip("0")


    def device_hint(ua: str) -> str:
        u = (ua or "").lower()
        if "iphone" in u:
            return "iPhone"
        if "ipad" in u:
            return "iPad"
        if "android" in u:
            return "Android"
        if "windows" in u:
            return "Windows PC"
        if "macintosh" in u or "mac os" in u:
            return "Mac"
        return "unknown device"

    lockout_alerts: dict[str, float] = {}  # lockout type -> last alert time
    ALERT_GAP = 15 * 60

    async def alert_admin(kind: str, ua: str) -> None:
        """Tell the admin phone(s) about a PIN lockout. At most one alert per 15 min per type."""
        if not s.push_enabled:
            return
        now = time.time()
        last = lockout_alerts.get(kind)
        if last is not None and now - last < ALERT_GAP:
            return
        lockout_alerts[kind] = now
        when = fmt_time(now)
        hint = device_hint(ua)
        if kind == "phone":
            body = f"Sauna page: a phone was locked out after {limiter.per_ip} wrong PINs ({when}, {hint})"
        else:
            body = (
                f"Sauna page: PIN entry was locked for everyone after {limiter.global_max} "
                f"wrong PINs ({when}, last try from {hint})"
            )
        try:
            subs = await store.all()
        except Exception as e:
            log.warning("push store read failed: %s", e)
            return
        admin = s.admin_name.strip().lower()
        targets = [x for x in subs if str(x.get("_name") or "").strip().lower() == admin]
        await send_push(targets, json.dumps({"title": "Sauna", "body": body, "tag": f"sauna-lockout-{kind}"}))

    async def send_push(subs: list[dict], payload: str) -> None:
        from pywebpush import WebPushException, webpush

        for sub in subs:
            info = {k: v for k, v in sub.items() if not k.startswith("_")}
            try:
                await asyncio.to_thread(
                    webpush,
                    subscription_info=info,
                    data=payload,
                    vapid_private_key=s.vapid_private,
                    vapid_claims={"sub": s.vapid_subject},
                    ttl=1800,
                )
            except WebPushException as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (404, 410):
                    try:
                        await store.delete(sub["endpoint"])
                    except Exception:
                        pass
                else:
                    log.warning("push failed (%s)", code)
            except Exception as e:
                log.warning("push failed: %s", type(e).__name__)

    async def notify(who: str | None, ready: float | None, exclude_device: str | None) -> None:
        if not s.push_enabled:
            return
        when = fmt_time(ready)
        if who:
            body = f"{who} is taking steam at {when}" if when else f"{who} turned the sauna on"
        else:
            body = f"The sauna was turned on, hot by {when}" if when else "The sauna was turned on"
        try:
            subs = await store.all()
        except Exception as e:  # storage down: skip, don't break control
            log.warning("push store read failed: %s", e)
            return
        targets = [x for x in subs if not (exclude_device and x.get("_device") == exclude_device)]
        await send_push(targets, json.dumps({"title": "Sauna", "body": body, "tag": "sauna-on"}))

    def clamp_target_c(temp_f: float) -> int:
        f = max(s.min_f, min(s.max_f, temp_f))
        c = f_to_c(f)
        return max(f_to_c(s.min_f), min(f_to_c(s.max_f), c))

    def public_state(state: SaunaState, sess: dict | None) -> dict:
        ready = hot_by(state)
        hot = is_hot(state)
        return {
            "on": state.on,
            "hot": hot,
            "current_f": c_to_f(state.current_c),
            "target_f": c_to_f(state.target_c),
            "hot_by": int(ready) if (ready and not hot) else None,
            "door_open": state.door_open,
            "name": state.name,
            "backend": state.backend,
            "you": (sess or {}).get("name") or "",
            "min_f": s.min_f,
            "max_f": s.max_f,
            "session_min": s.session_min,
            "server_now": int(time.time()),
        }

    def cloud_error(e: Exception) -> JSONResponse:
        if isinstance(e, HarviaNoDevicesError):
            msg = "Signed in to MyHarvia, but no sauna was found on that account."
            code = 502
        elif isinstance(e, HarviaAuthError):
            reason = getattr(e, "reason", "rejected")
            msg = {
                "unconfirmed": "MyHarvia says this account's email isn't confirmed yet.",
                "reset_required": "MyHarvia wants the password reset. Reset it in the MyHarvia app, then update it on the server.",
                "mfa": "MyHarvia asked for an extra sign-in step (verification code), which this page can't do.",
                "new_password": "MyHarvia wants a new password set before signing in. Do that in the MyHarvia app.",
            }.get(reason, "MyHarvia said the email or password is wrong.")
            code = 502
        else:
            msg = "Couldn't reach Harvia. Try again in a moment."
            code = 503
        log.warning("cloud error: %s: %s", type(e).__name__, e)
        return JSONResponse({"error": msg}, status_code=code)

    # ---------------- pages
    @app.get("/health")
    async def health():
        return {
            "ok": True,
            "pin_set": s.configured,
            "harvia_login_set": s.harvia_configured,
            "backend": "mock" if s.mock else s.backend,
        }

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js")
    async def sw():
        return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    @app.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ---------------- auth
    @app.get("/api/me")
    async def me(request: Request):
        sess = read_session(request)
        return {
            "signed_in": bool(sess),
            "name": (sess or {}).get("name") or "",
            "names": s.names,
            "per_person_pins": bool(s.users),
            "push_enabled": s.push_enabled,
            "vapid_public": s.vapid_public if s.push_enabled else "",
            "configured": s.configured,
            "harvia_configured": s.harvia_configured,
            "prompt": s.prompt,
            "demo": s.mock,
        }

    @app.post("/api/login")
    async def login(request: Request):
        if not s.configured:
            return JSONResponse({"error": "No PIN is set on the server yet."}, status_code=503)
        ip = client_ip(request)
        wait, kind = limiter.blocked_kind(ip)
        if wait:
            if kind:
                asyncio.create_task(alert_admin(kind, request.headers.get("user-agent", "")))
            return JSONResponse({"error": f"Too many tries. Wait {max(1, wait // 60)} min."}, status_code=429)
        try:
            body = await request.json()
        except Exception:
            body = {}
        pin = str(body.get("pin", ""))[:200]
        name = ""
        good = False
        if s.prompt:
            # Phrase mode: one shared answer, compared loosely but in constant time.
            given = normalize_answer(pin).encode()
            if s.pin and hmac.compare_digest(given, normalize_answer(s.pin).encode()):
                good = True
        elif s.users:
            for n, p in s.users.items():
                if hmac.compare_digest(pin.encode(), p.encode()):
                    good, name = True, n
        elif s.pin and hmac.compare_digest(pin.encode(), s.pin.encode()):
            good = True
        await asyncio.sleep(0.3)
        if not good:
            limiter.fail(ip)
            _, kind = limiter.blocked_kind(ip)  # this wrong PIN may have just caused a lockout
            if kind:
                asyncio.create_task(alert_admin(kind, request.headers.get("user-agent", "")))
            return JSONResponse({"error": "Wrong PIN"}, status_code=401)
        limiter.ok(ip)
        data = {"name": name, "dev": secrets.token_hex(8), "t": int(time.time())}
        resp = JSONResponse({"ok": True, "name": name, "names": s.names})
        set_cookie(resp, request, data)
        return resp

    @app.post("/api/name")
    async def set_name(request: Request):
        sess = require(request)
        if s.users:
            return {"ok": True, "name": sess.get("name", "")}
        body = await request.json()
        name = str(body.get("name", "")).strip()[:30]
        if not name:
            raise HTTPException(400, "Pick a name")
        sess = {**sess, "name": name}
        resp = JSONResponse({"ok": True, "name": name})
        set_cookie(resp, request, sess)
        return resp

    @app.post("/api/logout")
    async def logout(request: Request):
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ---------------- control
    @app.get("/api/status")
    async def status(request: Request):
        sess = require(request)
        if not s.harvia_configured:
            return JSONResponse(
                {"error": "Not set up yet: the MyHarvia login hasn't been added on the server."},
                status_code=503,
            )
        try:
            state = await read_state()
        except (HarviaError, httpx.HTTPError) as e:
            return cloud_error(e)
        return public_state(state, sess)

    @app.post("/api/power")
    async def power(request: Request):
        sess = require(request)
        body = await request.json()
        on = bool(body.get("on"))
        if on and body.get("confirm") is not True:
            raise HTTPException(400, "Confirm before turning on")
        if not s.harvia_configured:
            return JSONResponse(
                {"error": "Not set up yet: the MyHarvia login hasn't been added on the server."},
                status_code=503,
            )

        async with st["cmd_lock"]:
            try:
                did = await device_id()
                before = await read_state(max_age=0)
                if on and before.on:
                    return public_state(before, sess)  # already on: don't restart anything
                if on:
                    st["turned_on_by"] = sess.get("name") or "Someone"
                await client.set_active(did, on)
                st["cache"] = None
                # Give the heater a moment, then read the real state back.
                state = before
                for _ in range(4):
                    await asyncio.sleep(1.5)
                    st["cache"] = None
                    state = await client.get_state(did)
                    if state.on == on:
                        break
                if on and state.on and not before.on:
                    if st["seen_on_since"] is None:
                        st["seen_on_since"] = time.time()
                    st["was_on"] = True
                if on and state.on and not before.on:
                    asyncio.create_task(
                        notify(sess.get("name") or "Someone", hot_by(state), exclude_device=sess.get("dev"))
                    )
                if on and not state.on:
                    st["turned_on_by"] = None
                if not on:
                    st["turned_on_by"] = None
                st["cache"] = (time.time(), state)
                out = public_state(state, sess)
                if state.on != on:
                    out["warning"] = (
                        "The sauna didn't turn on. Check the door / safety switch and that remote "
                        "start is allowed at the panel."
                        if on
                        else "The sauna didn't turn off yet. Check again in a moment."
                    )
                return out
            except (HarviaError, httpx.HTTPError) as e:
                return cloud_error(e)

    @app.post("/api/target")
    async def target(request: Request):
        sess = require(request)
        body = await request.json()
        try:
            temp_f = float(body.get("temp_f"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Bad temperature")
        if not s.harvia_configured:
            return JSONResponse(
                {"error": "Not set up yet: the MyHarvia login hasn't been added on the server."},
                status_code=503,
            )

        c = clamp_target_c(temp_f)
        async with st["cmd_lock"]:
            try:
                did = await device_id()
                await client.set_target_c(did, c)
                st["cache"] = None
                await asyncio.sleep(1.0)
                state = await read_state(max_age=0)
            except (HarviaError, httpx.HTTPError) as e:
                return cloud_error(e)
        out = public_state(state, sess)
        out["sent_target_f"] = c_to_f(c)
        return out

    # ---------------- push
    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request):
        sess = require(request)
        body = await request.json()
        sub = body.get("subscription") or {}
        if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://"):
            raise HTTPException(400, "Bad subscription")
        keys = sub.get("keys") or {}
        clean = {"endpoint": sub["endpoint"], "keys": {"p256dh": keys.get("p256dh", ""), "auth": keys.get("auth", "")}}
        clean["_name"] = sess.get("name", "")
        clean["_device"] = sess.get("dev", "")
        try:
            await store.put(clean)
        except Exception as e:
            log.warning("push store write failed: %s", e)
            return JSONResponse({"error": "Couldn't save notifications"}, status_code=503)
        return {"ok": True}

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(request: Request):
        require(request)
        body = await request.json()
        ep = str(body.get("endpoint", ""))
        if ep:
            try:
                await store.delete(ep)
            except Exception:
                pass
        return {"ok": True}

    @app.on_event("shutdown")
    async def _close():
        await http.aclose()

    app.state.sauna = st
    app.state.store = store
    app.state.client = client
    app.state.settings = s
    return app


app = None if _env("SAUNA_NO_AUTOAPP") == "1" else create_app()
