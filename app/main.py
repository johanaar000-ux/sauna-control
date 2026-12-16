"""Sauna control web app: shared PIN-protected page for Aaron's family.

Env vars (never hard-code secrets):
  HARVIA_USER, HARVIA_PASS   MyHarvia login (Aaron pastes these into Render himself)
  SAUNA_PIN                  shared PIN for the page (or SAUNA_USERS for per-person PINs)
  SAUNA_USERS                optional JSON {"Aaron": "1234", "Dad": "5678", "Brother": "9012"}
  SAUNA_NAMES                optional names for the "Who are you?" pick, default "Aaron,Dad,Brother"
  HARVIA_BACKEND             auto (default) | xenio | fenix
  HARVIA_DEVICE_ID           optional, if the account has more than one sauna
  SAUNA_SESSION_MINUTES      heat-up session length, default 60
  SAUNA_MIN_TEMP_F / SAUNA_MAX_TEMP_F   wheel limits, default and hard limits 135 / 190 (env can only narrow)
  SAUNA_TZ                   time zone for push text, default America/Los_Angeles
  VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT   Web Push keys (optional; push off if missing)
  SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_TABLE  optional storage for push subscriptions
  SAUNA_MOCK=1               demo mode with a fake sauna (no Harvia calls)
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import math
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

from .heat import heatup_minutes
from .schedules import ACTIVE, MemoryScheduleStore, SupabaseScheduleStore, new_schedule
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
        # Aaron: don't offer "Brother" as a name.
        self.names = [
            n.strip()
            for n in _env("SAUNA_NAMES", "Aaron,Dad").split(",")
            if n.strip() and n.strip().lower() != "brother"
        ]
        self.admin_name = _env("SAUNA_ADMIN_NAME", "Aaron")
        if self.users:
            self.names = list(self.users.keys())
        self.session_min = float(_env("SAUNA_SESSION_MINUTES", "60"))
        self.heat_ref_f = float(_env("SAUNA_HEATUP_REF_F", "70"))
        self.heat_max_min = float(_env("SAUNA_HEATUP_MAX_MINUTES", "90"))
        self.tick_secret = _env("SAUNA_TICK_SECRET")
        self.sched_table = _env("SUPABASE_SCHEDULE_TABLE", "sauna_schedules")
        # Aaron: "MAX THE TEMP AT 190 AND BOTTOM AT 135." Hard limits, env can only narrow them.
        self.min_f = max(135, int(_env("SAUNA_MIN_TEMP_F", "135")))
        self.max_f = min(190, int(_env("SAUNA_MAX_TEMP_F", "190")))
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
def create_app(
    client: Any = None, store: Any = None, settings: Settings | None = None, sched_store: Any = None
) -> FastAPI:
    s = settings or Settings()
    @asynccontextmanager
    async def lifespan(_app):
        task = None
        loop_default = "0" if (s.mock or os.environ.get("PYTEST_CURRENT_TEST")) else "1"
        if os.environ.get("SAUNA_SCHED_LOOP", loop_default) == "1":
            task = asyncio.create_task(schedule_loop())
        yield
        if task:
            task.cancel()
        await http.aclose()

    app = FastAPI(title="Sauna", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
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
    if sched_store is None:
        sched_store = (
            SupabaseScheduleStore(s.supabase_url, s.supabase_key, s.sched_table, http)
            if s.supabase_url and s.supabase_key
            else MemoryScheduleStore()
        )
    signer = URLSafeTimedSerializer(s.secret, salt="sauna-session")
    limiter = PinLimiter()

    st: dict[str, Any] = {
        "device_id": s.device_id or None,
        "cache": None,  # (time, SaunaState)
        "was_on": None,
        "turned_on_by": None,  # name, when turned on from this page
        "seen_on_since": None,  # server time we first saw it on (fallback only)
        "session_start_f": None,  # temp (F) at the start of the current session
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

    def session_start(state: SaunaState) -> float | None:
        """Epoch when the current session started, from the device countdown if available."""
        now = time.time()
        rem, total = state.remaining_min, state.on_time_min
        if rem is not None and total and 0 <= rem <= total + 1:
            return now - max(total - rem, 0) * 60
        return st["seen_on_since"]

    def estimate_minutes(current_f: float | None, target_f: float | None) -> float | None:
        return heatup_minutes(current_f, target_f, s.session_min, s.heat_ref_f, s.heat_max_min)

    def hot_by(state: SaunaState) -> float | None:
        """Epoch seconds when the sauna should be hot. None when off.

        Estimate = session start + heat-up time for the temperature when it started.
        Fixed for the session (same on every phone, no jumping). If the start
        temperature wasn't seen (server restarted mid-session), estimate from the
        current temperature instead.
        """
        if not state.on:
            return None
        target_f = c_to_f(state.target_c)
        start = session_start(state)
        base_f = st["session_start_f"]
        if base_f is None:
            base_f = c_to_f(state.current_c)
            if start is not None and time.time() - start < 180:
                st["session_start_f"] = base_f  # seen near the start: remember it
        mins = estimate_minutes(base_f, target_f)
        if mins is None:
            mins = s.session_min
        if start is None:
            start = time.time()
        ready = start + mins * 60
        # Running slower than expected: don't show a time in the past while still heating.
        return max(ready, time.time() + 60) if not is_hot(state) else ready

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
            st["session_start_f"] = None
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

    def limit_c() -> tuple[int, int]:
        # Whole °C, rounded inward so the real setpoint stays within min_f..max_f.
        lo = math.ceil((s.min_f - 32) * 5 / 9 - 1e-9)
        hi = math.floor((s.max_f - 32) * 5 / 9 + 1e-9)
        return lo, hi

    def clamp_target_c(temp_f: float) -> int:
        lo, hi = limit_c()
        f = max(s.min_f, min(s.max_f, temp_f))
        return max(lo, min(hi, f_to_c(f)))

    def wheel_limits_f() -> tuple[int, int]:
        lo, hi = limit_c()
        return c_to_f(lo), c_to_f(hi)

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
            "min_f": wheel_limits_f()[0],
            "max_f": wheel_limits_f()[1],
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


    # ---------------- scheduler
    sched_lock = asyncio.Lock()
    LATE_GRACE = 20 * 60  # start up to 20 min after the planned start; later = missed

    async def scheduled_start(item: dict) -> None:
        """Start the sauna for a schedule. Reads the real state back."""
        target_c = clamp_target_c(item["target_f"])
        async with st["cmd_lock"]:
            did = await device_id()
            before = await client.get_state(did)
            if before.on:
                item.update(status="skipped", note="Sauna was already on")
                await sched_store.put(item)
                return
            await client.set_target_c(did, target_c)
            st["turned_on_by"] = "Schedule"
            await client.set_active(did, True)
            state = before
            for _ in range(4):
                await asyncio.sleep(1.5)
                state = await client.get_state(did)
                if state.on:
                    break
            st["cache"] = (time.time(), state)
        if state.on:
            st["seen_on_since"] = st["seen_on_since"] or time.time()
            st["was_on"] = True
            item.update(status="started", note="")
            await sched_store.put(item)
            log.info("schedule %s started the sauna", item["id"])
            asyncio.create_task(notify_scheduled(item, state))
        else:
            st["turned_on_by"] = None
            item.update(status="failed", note="The sauna didn't turn on")
            await sched_store.put(item)
            log.warning("schedule %s: sauna didn't turn on", item["id"])

    async def notify_scheduled(item: dict, state: SaunaState) -> None:
        if not s.push_enabled:
            return
        ready = hot_by(state) or item["ready_at"]
        body = f"Scheduled sauna on, hot by {fmt_time(ready)}"
        try:
            subs = await store.all()
        except Exception as e:
            log.warning("push store read failed: %s", e)
            return
        targets = [x for x in subs if not (item.get("created_dev") and x.get("_device") == item["created_dev"])]
        await send_push(targets, json.dumps({"title": "Sauna", "body": body, "tag": "sauna-on"}))

    async def run_due_schedules() -> dict:
        """Check schedules and start the ones that are due. Safe to call often."""
        if not s.harvia_configured:
            return {"checked": 0, "note": "harvia login not set"}
        started = 0
        async with sched_lock:
            items = [x for x in await sched_store.list() if x.get("status") in ACTIVE]
            for item in items:
                now = time.time()
                if item["status"] == "starting":
                    if now - float(item.get("starting_at") or now) > 300:
                        item.update(status="failed", note="Interrupted while starting")
                        await sched_store.put(item)
                    continue
                try:
                    state = await read_state(max_age=30)
                except (HarviaError, httpx.HTTPError) as e:
                    log.warning("schedule check: can't read sauna: %s", type(e).__name__)
                    break
                cur_f = c_to_f(state.current_c)
                mins = estimate_minutes(cur_f, item["target_f"]) or s.session_min
                start_at = item["ready_at"] - mins * 60
                if now < start_at:
                    continue
                if state.on:
                    item.update(status="skipped", note="Sauna was already on")
                    await sched_store.put(item)
                    continue
                if now > start_at + LATE_GRACE:
                    item.update(status="missed", note="Too late to start")
                    await sched_store.put(item)
                    continue
                item.update(status="starting", starting_at=now)
                await sched_store.put(item)
                try:
                    await scheduled_start(item)
                    started += item["status"] == "started"
                except (HarviaError, httpx.HTTPError) as e:
                    item.update(status="failed", note="Couldn't reach Harvia")
                    await sched_store.put(item)
                    log.warning("schedule %s failed: %s", item["id"], type(e).__name__)
        return {"checked": len(items), "started": started}

    async def schedule_loop() -> None:
        await asyncio.sleep(20)
        while True:
            try:
                await run_due_schedules()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("schedule loop error: %s", type(e).__name__)
            await asyncio.sleep(60)

    def public_schedule(x: dict, cur_f: float | None) -> dict:
        mins = estimate_minutes(cur_f, x["target_f"]) or s.session_min
        return {
            "id": x["id"],
            "ready_at": int(x["ready_at"]),
            "start_at": int(x["ready_at"] - mins * 60),
            "target_f": x["target_f"],
            "by": x.get("created_by") or "",
            "status": x.get("status"),
            "note": x.get("note") or "",
        }

    @app.get("/api/schedules")
    async def list_schedules(request: Request):
        require(request)
        cur_f = None
        try:
            if s.harvia_configured:
                cur_f = c_to_f((await read_state(max_age=60)).current_c)
        except (HarviaError, httpx.HTTPError):
            cur_f = None
        items = await sched_store.list()
        now = time.time()
        upcoming = [public_schedule(x, cur_f) for x in items if x.get("status") in ACTIVE]
        recent = [
            public_schedule(x, cur_f)
            for x in items
            if x.get("status") not in ACTIVE and x["ready_at"] > now - 12 * 3600
        ]
        return {
            "upcoming": upcoming,
            "recent": recent[-3:],
            "storage": sched_store.kind,
            "current_f": cur_f,
        }

    @app.post("/api/schedules")
    async def add_schedule(request: Request):
        sess = require(request)
        body = await request.json()
        try:
            ready_at = float(body.get("ready_at"))
            target_f = float(body.get("target_f"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Pick a time and temperature")
        now = time.time()
        if ready_at < now + 5 * 60:
            return JSONResponse({"error": "Pick a time at least 5 minutes from now."}, status_code=400)
        if ready_at > now + 7 * 86400:
            return JSONResponse({"error": "Pick a time within the next 7 days."}, status_code=400)
        target_f = c_to_f(clamp_target_c(target_f))
        items = await sched_store.list()
        if sum(1 for x in items if x.get("status") in ACTIVE) >= 10:
            return JSONResponse({"error": "Too many scheduled sessions."}, status_code=400)
        item = new_schedule(ready_at, target_f, sess.get("name") or "", sess.get("dev") or "")
        await sched_store.put(item)
        return {"ok": True, "id": item["id"]}

    @app.post("/api/schedules/{sid}/cancel")
    async def cancel_schedule(sid: str, request: Request):
        require(request)
        item = await sched_store.get(sid)
        if not item:
            raise HTTPException(404, "Not found")
        if item.get("status") in ACTIVE:
            item.update(status="cancelled", note="")
            await sched_store.put(item)
        return {"ok": True}

    @app.api_route("/api/tick", methods=["GET", "POST"])
    async def tick(request: Request):
        """Called by an external cron every few minutes: keeps the free service awake
        and starts due schedules. Protected by SAUNA_TICK_SECRET."""
        if not s.tick_secret:
            raise HTTPException(404, "Not found")
        auth = request.headers.get("authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("x-tick-secret", "")
        if not hmac.compare_digest(given.encode(), s.tick_secret.encode()):
            raise HTTPException(403, "Forbidden")
        result = await run_due_schedules()
        return {"ok": True, **result}


    app.state.sauna = st
    app.state.store = store
    app.state.client = client
    app.state.settings = s
    app.state.sched_store = sched_store
    app.state.run_due_schedules = run_due_schedules
    return app


app = None if _env("SAUNA_NO_AUTOAPP") == "1" else create_app()
