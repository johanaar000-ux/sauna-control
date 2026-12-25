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
  SUPABASE_URL, SUPABASE_SERVICE_KEY   optional Supabase (not Piper) for the family notebook
  SUPABASE_STATE_TABLE       default sauna_state, one jsonb row that holds everything
  SAUNA_DATA_DIR             JSON file folder; default data/ outside tests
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
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles


class FreshStatic(StaticFiles):
    """CSS and JS must revalidate. Without Cache-Control, phones keep a stale sheet."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        lower = path.lower()
        if lower.endswith((".css", ".js", ".webmanifest", ".html")):
            response.headers["Cache-Control"] = "no-cache"
        elif lower.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico")):
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .heat import heatup_minutes
from .gift import gift_revealed, new_ui_for, push_audience
from .leaderboard import all_boards
from .learn import blend_heatup, rate_info
from .persist import (
    PushView,
    SchedView,
    make_blob,
    merge_by_id,
    merge_favorites,
    merge_sessions,
    public_vault,
    sanitize_heat,
    sanitize_schedule,
    sanitize_session,
)
from .temps import (
    KEEP_AWAKE_EVERY_S,
    RECORD_EVERY_S,
    compact_reading,
    detect_visits,
    emit,
    expand_readings,
    measured_peak,
    power_log_line,
    skip_log_line,
    temp_log_line,
    utc_stamp,
    visit_log_line,
)
from .schedules import ACTIVE, new_schedule, roll_weekly, stamp_weekly, next_weekly_ts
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
        self.state_table = _env("SUPABASE_STATE_TABLE", "sauna_state")
        self.data_dir = _env("SAUNA_DATA_DIR")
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
        try:
            await blob.load()
        except Exception as e:
            log.warning("state load failed: %s", type(e).__name__)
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
    blob = make_blob(s, http)
    if store is None:
        store = PushView(blob)
    if sched_store is None:
        sched_store = SchedView(blob)
    signer = URLSafeTimedSerializer(s.secret, salt="sauna-session")
    limiter = PinLimiter()

    st: dict[str, Any] = {
        "device_id": s.device_id or None,
        "cache": None,  # (time, SaunaState)
        "was_on": None,
        "turned_on_by": None,  # name, when turned on from this page
        "seen_on_since": None,  # server time we first saw it on (fallback only)
        "session_start_f": None,  # temp (F) at the start of the current session
        "last_temp_at": None,  # last stored reading for the live session
        "last_keep_awake": 0,
        "trace_finished": None,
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
        base = heatup_minutes(current_f, target_f, s.session_min, s.heat_ref_f, s.heat_max_min)
        try:
            samples = list(blob.doc.get("heat") or [])
        except Exception:
            samples = []
        return blend_heatup(current_f, target_f, samples, base, s.heat_max_min)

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

    def restore_active() -> None:
        """Bring the in-memory session back from the notebook, including after a vault restore."""
        active = blob.doc.get("active")
        if not isinstance(active, dict):
            return
        sid = str(active.get("id") or "")
        if not sid:
            return
        try:
            started = float(active.get("at") or 0)
        except (TypeError, ValueError):
            return
        if started and time.time() - started > 6 * 3600:
            return
        if st.get("session_token") and st.get("session_token") != sid:
            return
        st["session_token"] = sid
        if not st.get("turned_on_by"):
            st["turned_on_by"] = active.get("by") or None
        if started and not st.get("seen_on_since"):
            st["seen_on_since"] = started
        if active.get("start_f") is not None and st.get("session_start_f") is None:
            st["session_start_f"] = active.get("start_f")
        if not st.get("session_dev"):
            st["session_dev"] = active.get("dev") or ""
        st["hot_sent"] = bool(active.get("hot_sent") or st.get("hot_sent"))
        st["ending_sent"] = bool(active.get("ending_sent") or st.get("ending_sent"))
        st["stall_sent"] = bool(active.get("stall_sent") or st.get("stall_sent"))
        st["cold_sent"] = bool(active.get("cold_sent") or st.get("cold_sent"))
        if st.get("was_on") is None:
            st["was_on"] = True
        st["was_hot"] = bool(active.get("hot_sent") or st.get("was_hot"))
        readings = expand_readings(blob.trace_for(sid).get("readings"))
        if readings and st.get("last_temp_at") is None:
            st["last_temp_at"] = readings[-1]["t"]

    def live_session_id() -> str | None:
        sid = st.get("session_token")
        if sid:
            return str(sid)
        active = blob.doc.get("active") if isinstance(blob.doc.get("active"), dict) else None
        sid = (active or {}).get("id")
        return str(sid) if sid else None

    async def ensure_session(state: SaunaState) -> None:
        """A heater that is on always needs a session id, even after a restart."""
        restore_active()
        if not state.on or st.get("session_token"):
            return
        if st.get("seen_on_since") is None:
            st["seen_on_since"] = time.time()
        if not st.get("turned_on_by"):
            st["turned_on_by"] = "Someone"
        await record_session(st.get("turned_on_by") or "Someone", state)

    async def record_session(by: str, state: SaunaState) -> dict | None:
        if st.get("session_token"):
            return None
        sid = secrets.token_hex(4)
        st["session_token"] = sid
        target_f = c_to_f(state.target_c)
        start_f = st.get("session_start_f")
        if start_f is None:
            start_f = c_to_f(state.current_c)
            st["session_start_f"] = start_f
        item = {
            "id": sid,
            "by": by or "Someone",
            "at": st.get("seen_on_since") or time.time(),
            "target_f": target_f,
            "start_f": start_f,
            "peak_f": start_f,
            "dev": st.get("session_dev") or "",
            "updated_at": time.time(),
        }
        try:
            await blob.add_session(item)
        except Exception as e:
            log.warning("session save failed: %s", type(e).__name__)
        return item

    async def on_became_hot(state: SaunaState) -> None:
        st["hot_sent"] = True
        start = session_start(state) or st.get("seen_on_since")
        start_f = st.get("session_start_f")
        target_f = c_to_f(state.target_c)
        if start and start_f is not None and target_f is not None:
            minutes = (time.time() - float(start)) / 60
            if 5 <= minutes <= 120 and target_f > float(start_f) + 10:
                try:
                    await blob.add_heat({
                        "id": st.get("session_token") or secrets.token_hex(4),
                        "start_f": float(start_f),
                        "target_f": float(target_f),
                        "minutes": round(minutes, 1),
                        "at": time.time(),
                        "updated_at": time.time(),
                    })
                except Exception as e:
                    log.warning("heat sample save failed: %s", type(e).__name__)
        try:
            await blob.mark_active(hot_sent=True)
        except Exception:
            pass
        asyncio.create_task(push_body("Sauna's hot", "sauna-hot", st.get("session_dev")))

    async def log_new_visits(sid: str, readings) -> list[dict]:
        visits = detect_visits(readings)
        logged = set(blob.trace_for(sid).get("logged") or [])
        for visit in visits:
            key = f"{int(visit['start'])}-{int(visit['end'])}"
            if key in logged:
                continue
            emit(visit_log_line(
                sid,
                "guess",
                ts=utc_stamp(visit["start"]),
                start=utc_stamp(visit["start"]),
                end=utc_stamp(visit["end"]),
                drop_f=int(visit["drop_f"]),
                peak_f=int(visit["peak_f"]),
                low_f=int(visit["low_f"]),
            ))
            await blob.mark_visit_logged(sid, key)
            logged.add(key)
        return visits

    async def note_reading(state: SaunaState, force: bool = False) -> None:
        sid = live_session_id()
        if not sid:
            emit(skip_log_line("no-session", on=bool(state.on)))
            return
        cur_f = c_to_f(state.current_c)
        if cur_f is None:
            emit(skip_log_line("no-temp", sid=str(sid), on=bool(state.on)))
            return
        if state.on:
            try:
                await blob.note_peak(str(sid), int(cur_f))
            except Exception as e:
                log.warning("peak save failed: %s", type(e).__name__)
        now = time.time()
        last = st.get("last_temp_at")
        if not force and last is not None and now - float(last) < RECORD_EVERY_S:
            return
        reading = {
            "t": now,
            "f": int(cur_f),
            "target_f": c_to_f(state.target_c),
            "on": bool(state.on),
        }
        try:
            stored = await blob.add_reading(str(sid), compact_reading(reading))
        except Exception as e:
            emit(skip_log_line("save-failed", sid=str(sid), err=type(e).__name__))
            return
        st["last_temp_at"] = now
        emit(temp_log_line(str(sid), reading))
        try:
            await log_new_visits(str(sid), stored)
        except Exception as e:
            emit(skip_log_line("visit-failed", sid=str(sid), err=type(e).__name__))

    async def finish_trace(sid: str, state: SaunaState | None = None) -> None:
        if state is not None:
            await note_reading(state, force=True)
        trace = blob.trace_for(sid)
        readings = trace.get("readings") or []
        visits = await log_new_visits(sid, readings)
        peak = None
        for item in blob.doc.get("sessions") or []:
            if isinstance(item, dict) and item.get("id") == sid and item.get("peak_f") is not None:
                try:
                    peak = int(item["peak_f"])
                except (TypeError, ValueError):
                    peak = None
                break
        if peak is None:
            peak = measured_peak(readings)
        emit(visit_log_line(
            sid,
            "summary",
            ts=utc_stamp(time.time()),
            peak_f=peak,
            readings=len(expand_readings(readings)),
            visits=len(visits),
        ))

    async def on_session_end(state: SaunaState | None = None) -> None:
        sid = live_session_id()
        if sid and st.get("trace_finished") == sid:
            return
        started = st.get("seen_on_since")
        if sid and started:
            try:
                await blob.stamp_session_minutes(sid, (time.time() - float(started)) / 60)
            except Exception as e:
                log.warning("session minutes save failed: %s", type(e).__name__)
        if sid:
            try:
                await finish_trace(sid, state)
                st["trace_finished"] = sid
            except Exception as e:
                emit(skip_log_line("finish-failed", sid=str(sid), err=type(e).__name__))
        else:
            emit(skip_log_line("no-session-at-end", on=False))
        if st.get("cold_sent"):
            return
        st["cold_sent"] = True
        long_enough = bool(started) and time.time() - float(started) >= 120
        hot_already = bool(st.get("hot_sent"))
        try:
            if long_enough or hot_already:
                cold = {"at": time.time(), "by": st.get("turned_on_by") or "", "updated_at": time.time()}
                await blob.set_cold(cold)
                asyncio.create_task(push_body("Session over. Cold plunge time?", "sauna-cold", None))
            else:
                await blob.clear_active()
        except Exception as e:
            log.warning("session end save failed: %s", type(e).__name__)

    async def note_state(state: SaunaState) -> None:
        restore_active()
        was = st.get("was_on")
        was_hot = st.get("was_hot")
        hot = is_hot(state)
        if state.on:
            await ensure_session(state)
        if state.on and was is False and st.get("turned_on_by") == "Someone":
            # Turned on somewhere else (panel or MyHarvia app).
            asyncio.create_task(notify(None, hot_by(state), exclude_device=None))
        elif state.on and st.get("seen_on_since") is None:
            st["seen_on_since"] = time.time()
        if state.on and hot and was_hot is False and not st.get("hot_sent"):
            await on_became_hot(state)
        if not state.on and (was or live_session_id()):
            await on_session_end(state)
        if not state.on:
            st["seen_on_since"] = None
            st["turned_on_by"] = None
            st["session_start_f"] = None
            st["session_token"] = None
            st["was_hot"] = None
            st["last_temp_at"] = None
        else:
            st["was_hot"] = hot
            await note_reading(state)
        st["was_on"] = state.on

    async def track_transition(state: SaunaState) -> None:
        await note_state(state)

    def turns_off_at(state: SaunaState) -> float | None:
        if not state.on:
            return None
        if state.remaining_min is not None:
            return time.time() + float(state.remaining_min) * 60
        start = session_start(state)
        total = state.on_time_min or s.session_min
        if start:
            return float(start) + float(total) * 60
        return None

    def heat_progress(state: SaunaState) -> float | None:
        if not state.on or is_hot(state):
            return None
        start_f = st.get("session_start_f")
        cur = c_to_f(state.current_c)
        tgt = c_to_f(state.target_c)
        if start_f is not None and cur is not None and tgt is not None and tgt > start_f:
            return round(max(0.0, min(1.0, (cur - start_f) / (tgt - start_f))), 3)
        start = session_start(state)
        if start and tgt is not None:
            mins = estimate_minutes(start_f if start_f is not None else cur, tgt) or s.session_min
            if mins <= 0:
                return 1.0
            return round(max(0.0, min(1.0, (time.time() - float(start)) / (mins * 60))), 3)
        return None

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

        try:
            tag = str(json.loads(payload).get("tag") or "")
        except Exception:
            tag = ""
        subs = push_audience(subs, tag)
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

    async def push_body(body: str, tag: str, exclude_device: str | None) -> None:
        if not s.push_enabled:
            return
        try:
            subs = await store.all()
        except Exception as e:
            log.warning("push store read failed: %s", e)
            return
        targets = [x for x in subs if not (exclude_device and x.get("_device") == exclude_device)]
        await send_push(targets, json.dumps({"title": "Sauna", "body": body, "tag": tag}))

    async def notify(who: str | None, ready: float | None, exclude_device: str | None) -> None:
        when = fmt_time(ready)
        if who:
            body = f"{who} is taking steam at {when}" if when else f"{who} turned the sauna on"
        else:
            body = f"The sauna was turned on, hot by {when}" if when else "The sauna was turned on"
        await push_body(body, "sauna-on", exclude_device)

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

    def favorite_f(name: str) -> int | None:
        fav = (blob.doc.get("favorites") or {}).get(name or "")
        if isinstance(fav, dict) and fav.get("temp_f") is not None:
            try:
                return int(fav["temp_f"])
            except (TypeError, ValueError):
                return None
        return None

    def cold_public() -> dict | None:
        cold = blob.doc.get("cold")
        if not isinstance(cold, dict):
            return None
        try:
            at = float(cold.get("at") or 0)
        except (TypeError, ValueError):
            return None
        if time.time() - at > 45 * 60:
            return None
        return {"at": int(at), "by": cold.get("by") or ""}

    def public_state(state: SaunaState, sess: dict | None) -> dict:
        ready = hot_by(state)
        hot = is_hot(state)
        you = (sess or {}).get("name") or ""
        off = turns_off_at(state)
        rate, n = rate_info(blob.doc.get("heat"))
        return {
            "on": state.on,
            "hot": hot,
            "current_f": c_to_f(state.current_c),
            "target_f": c_to_f(state.target_c),
            "hot_by": int(ready) if (ready and not hot) else None,
            "door_open": state.door_open,
            "name": state.name,
            "backend": state.backend,
            "you": you,
            "by": st.get("turned_on_by") if state.on else None,
            "off_at": int(off) if off else None,
            "progress": heat_progress(state),
            "session_id": st.get("session_token") if state.on else None,
            "favorite_f": favorite_f(you),
            "cold": cold_public(),
            "heat_rate": rate,
            "heat_samples": n,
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

    UI_COOKIE = "sauna_ui"

    def apply_ui_cookie(resp: Response, new: bool) -> Response:
        if new:
            resp.set_cookie(UI_COOKIE, "new", max_age=SESSION_DAYS * 86400, path="/", samesite="lax")
        else:
            resp.delete_cookie(UI_COOKIE, path="/")
        return resp

    @app.get("/")
    async def index(request: Request):
        sess = read_session(request)
        name = (sess or {}).get("name") or ""
        new = new_ui_for(name)
        page = STATIC / "index.html" if new else STATIC / "legacy" / "index.html"
        resp = FileResponse(page, headers={"Cache-Control": "no-cache"})
        return apply_ui_cookie(resp, new)

    @app.get("/sw.js")
    async def sw():
        return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    def _manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest")
    async def manifest():
        return _manifest()

    @app.get("/manifest.json")
    async def manifest_json():
        return _manifest()

    app.mount("/static", FreshStatic(directory=STATIC), name="static")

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
            "revealed": gift_revealed(),
            "ui": "new" if new_ui_for((sess or {}).get("name") or "") else "legacy",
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
        new = new_ui_for(name)
        resp = JSONResponse({"ok": True, "name": name, "names": s.names, "ui": "new" if new else "legacy"})
        set_cookie(resp, request, data)
        return apply_ui_cookie(resp, new)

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
        new = new_ui_for(name)
        resp = JSONResponse({"ok": True, "name": name, "ui": "new" if new else "legacy"})
        set_cookie(resp, request, sess)
        return apply_ui_cookie(resp, new)

    @app.post("/api/logout")
    async def logout(request: Request):
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        resp.delete_cookie("sauna_ui", path="/")
        return resp

    @app.get("/logout")
    @app.get("/switch")
    async def logout_get(request: Request):
        # Lets anyone on the legacy page (which has no sign-out button) get back
        # to the sign-in page. Page look is unchanged.
        resp = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(COOKIE, path="/")
        resp.delete_cookie("sauna_ui", path="/")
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
        emit(power_log_line(on))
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
                    st["session_token"] = None
                    st["trace_finished"] = None
                    st["cold_sent"] = False
                    st["ending_sent"] = False
                    st["stall_sent"] = False
                    st["hot_sent"] = False
                    st["session_start_f"] = c_to_f(before.current_c)
                    st["turned_on_by"] = sess.get("name") or "Someone"
                    st["session_dev"] = sess.get("dev") or ""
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
                    asyncio.create_task(
                        notify(sess.get("name") or "Someone", hot_by(state), exclude_device=sess.get("dev"))
                    )
                    await record_session(sess.get("name") or "Someone", state)
                await note_state(state)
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

    async def settle(item: dict, status: str, note: str) -> bool:
        """Record how a schedule run ended. Weekly ones roll to next week and stay pending."""
        now = time.time()
        if item.get("repeat") == "weekly":
            if status in ("missed", "failed"):
                item["alert"] = status
                item["alert_note"] = note
            roll_weekly(item, s.tz, now)
            await sched_store.put(item)
            return status == "started"
        item["status"] = status
        item["note"] = note
        item["updated_at"] = now
        if status in ("missed", "failed"):
            item["alert"] = status
            item["alert_note"] = note
        await sched_store.put(item)
        return status == "started"

    async def scheduled_start(item: dict) -> bool:
        """Start the sauna for a schedule. Reads the real state back."""
        target_c = clamp_target_c(item["target_f"])
        async with st["cmd_lock"]:
            did = await device_id()
            before = await client.get_state(did)
            if before.on:
                await settle(item, "skipped", "Sauna was already on")
                return False
            await client.set_target_c(did, target_c)
            who = item.get("created_by") or "Schedule"
            st["session_token"] = None
            st["cold_sent"] = False
            st["ending_sent"] = False
            st["stall_sent"] = False
            st["hot_sent"] = False
            st["session_start_f"] = c_to_f(before.current_c)
            st["turned_on_by"] = who
            st["session_dev"] = item.get("created_dev") or ""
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
            await record_session(who, state)
            await note_state(state)
            st["cache"] = (time.time(), state)
            await settle(item, "started", "")
            log.info("schedule %s started the sauna", item["id"])
            asyncio.create_task(notify_scheduled(item, state))
            return True
        st["turned_on_by"] = None
        await settle(item, "failed", "The sauna didn't turn on")
        log.warning("schedule %s: sauna didn't turn on", item["id"])
        return False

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
                        await settle(item, "failed", "Interrupted while starting")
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
                    await settle(item, "skipped", "Sauna was already on")
                    continue
                if now > start_at + LATE_GRACE:
                    await settle(item, "missed", "Too late to start")
                    continue
                item.update(status="starting", starting_at=now, updated_at=now)
                await sched_store.put(item)
                try:
                    started += int(await scheduled_start(item))
                except (HarviaError, httpx.HTTPError) as e:
                    await settle(item, "failed", "Couldn't reach Harvia")
                    log.warning("schedule %s failed: %s", item["id"], type(e).__name__)
        return {"checked": len(items), "started": started}

    async def keep_awake_ping() -> None:
        url = _env("RENDER_EXTERNAL_URL")
        if not url:
            host = _env("RENDER_EXTERNAL_HOSTNAME")
            url = f"https://{host}" if host else ""
        if not url:
            return
        try:
            await http.get(url.rstrip("/") + "/health", timeout=10)
        except Exception as e:
            emit(skip_log_line("keep-awake-failed", err=type(e).__name__))

    async def keep_awake() -> None:
        cache = st.get("cache")
        heater_on = bool(cache and cache[1].on)
        if not heater_on:
            return
        now = time.time()
        last = float(st.get("last_keep_awake") or 0)
        if last and now - last < KEEP_AWAKE_EVERY_S:
            return
        st["last_keep_awake"] = now
        ping = getattr(app.state, "keep_awake_ping", None) or keep_awake_ping
        await ping()

    async def schedule_loop() -> None:
        await asyncio.sleep(20)
        try:
            if s.harvia_configured:
                await read_state(max_age=0)
                await keep_awake()
        except Exception as e:
            emit(skip_log_line("startup-read-failed", err=type(e).__name__))
        while True:
            try:
                await run_due_schedules()
                await run_notices()
                await keep_awake()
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
            "repeat": x.get("repeat") or "",
            "alert": x.get("alert") or "",
            "alert_note": x.get("alert_note") or "",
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
        repeat = "weekly" if body.get("repeat") == "weekly" else ""
        now = time.time()
        if repeat == "weekly" and ready_at < now + 5 * 60:
            tmp = {"ready_at": ready_at}
            stamp_weekly(tmp, s.tz)
            ready_at = next_weekly_ts(tmp["weekday"], tmp["hour"], tmp["minute"], s.tz, now)
        if ready_at < now + 5 * 60:
            return JSONResponse({"error": "Pick a time at least 5 minutes from now."}, status_code=400)
        horizon = 8 * 86400 if repeat == "weekly" else 7 * 86400
        if ready_at > now + horizon:
            return JSONResponse({"error": "Pick a time within the next 7 days."}, status_code=400)
        target_f = c_to_f(clamp_target_c(target_f))
        items = await sched_store.list()
        if sum(1 for x in items if x.get("status") in ACTIVE) >= 10:
            return JSONResponse({"error": "Too many scheduled sessions."}, status_code=400)
        item = new_schedule(ready_at, target_f, sess.get("name") or "", sess.get("dev") or "", repeat, s.tz)
        await sched_store.put(item)
        return {"ok": True, "id": item["id"]}

    @app.post("/api/schedules/{sid}/cancel")
    async def cancel_schedule(sid: str, request: Request):
        require(request)
        item = await sched_store.get(sid)
        if not item:
            raise HTTPException(404, "Not found")
        if item.get("status") in ACTIVE:
            item.update(status="cancelled", note="", alert="", alert_note="", updated_at=time.time())
            await sched_store.put(item)
        return {"ok": True}

    @app.post("/api/schedules/{sid}/edit")
    async def edit_schedule(sid: str, request: Request):
        require(request)
        item = await sched_store.get(sid)
        if not item:
            raise HTTPException(404, "Not found")
        if item.get("status") != "pending":
            return JSONResponse({"error": "That schedule can't be edited now."}, status_code=400)
        body = await request.json()
        try:
            ready_at = float(body.get("ready_at"))
            target_f = float(body.get("target_f"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Pick a time and temperature")
        repeat = "weekly" if body.get("repeat") == "weekly" else ""
        now = time.time()
        if repeat == "weekly" and ready_at < now + 5 * 60:
            tmp = {"ready_at": ready_at}
            stamp_weekly(tmp, s.tz)
            ready_at = next_weekly_ts(tmp["weekday"], tmp["hour"], tmp["minute"], s.tz, now)
        if ready_at < now + 5 * 60:
            return JSONResponse({"error": "Pick a time at least 5 minutes from now."}, status_code=400)
        horizon = 8 * 86400 if repeat == "weekly" else 7 * 86400
        if ready_at > now + horizon:
            return JSONResponse({"error": "Pick a time within the next 7 days."}, status_code=400)
        item["ready_at"] = ready_at
        item["target_f"] = c_to_f(clamp_target_c(target_f))
        item["repeat"] = repeat
        item["updated_at"] = now
        item["alert"] = ""
        item["alert_note"] = ""
        if repeat == "weekly":
            stamp_weekly(item, s.tz)
        else:
            item.pop("weekday", None)
            item.pop("hour", None)
            item.pop("minute", None)
        await sched_store.put(item)
        return {"ok": True, "id": sid}

    @app.post("/api/schedules/{sid}/ack")
    async def ack_schedule(sid: str, request: Request):
        require(request)
        item = await sched_store.get(sid)
        if not item:
            raise HTTPException(404, "Not found")
        item["alert"] = ""
        item["alert_note"] = ""
        item["updated_at"] = time.time()
        await sched_store.put(item)
        return {"ok": True}

    async def run_notices() -> dict:
        """10-minute warning, and a nudge if heat-up has stalled. Once per session."""
        if not s.harvia_configured:
            return {"notices": 0}
        try:
            state = await read_state(max_age=0)
        except (HarviaError, httpx.HTTPError) as e:
            emit(skip_log_line("read-failed", err=type(e).__name__))
            return {"notices": 0}
        if not state.on:
            await keep_awake()
            return {"notices": 0}
        sent = 0
        off = turns_off_at(state)
        now = time.time()
        if off and 7 * 60 <= (off - now) <= 12 * 60 and not st.get("ending_sent"):
            st["ending_sent"] = True
            await push_body("Sauna turns off in about 10 minutes", "sauna-ending", None)
            try:
                await blob.mark_active(ending_sent=True)
            except Exception:
                pass
            sent += 1
        if not is_hot(state) and not st.get("stall_sent"):
            start = session_start(state) or st.get("seen_on_since")
            start_f = st.get("session_start_f")
            cur_f = c_to_f(state.current_c)
            tgt_f = c_to_f(state.target_c)
            if start and start_f is not None and cur_f is not None and tgt_f is not None:
                elapsed = (now - float(start)) / 60
                expect = estimate_minutes(start_f, tgt_f) or s.session_min
                rise = cur_f - float(start_f)
                need = tgt_f - float(start_f)
                if elapsed > float(expect) + 10 and need > 15 and rise < 0.25 * need:
                    st["stall_sent"] = True
                    await push_body(
                        "The sauna has been heating a long time and isn't getting hot.",
                        "sauna-stall",
                        None,
                    )
                    try:
                        await blob.mark_active(stall_sent=True)
                    except Exception:
                        pass
                    sent += 1
        await keep_awake()
        return {"notices": sent}

    def _ts(d: dict | None) -> float:
        try:
            return float((d or {}).get("updated_at") or (d or {}).get("at") or 0)
        except (TypeError, ValueError):
            return 0

    async def merge_client_vault(incoming: dict) -> None:
        if not isinstance(incoming, dict):
            return
        now = time.time()
        client_sched = []
        for raw in (incoming.get("schedules") or [])[:40]:
            item = sanitize_schedule(raw, now)
            if item:
                client_sched.append(item)
        merged_sched = merge_by_id(await sched_store.list(), client_sched, 40)
        for item in merged_sched:
            await sched_store.put(item)
        client_sessions = []
        for raw in (incoming.get("sessions") or [])[:200]:
            item = sanitize_session(raw, now)
            if item:
                client_sessions.append(item)
        client_heat = []
        for raw in (incoming.get("heat") or [])[:80]:
            item = sanitize_heat(raw)
            if item:
                client_heat.append(item)
        raw_fav = incoming.get("favorites") if isinstance(incoming.get("favorites"), dict) else {}
        async with blob.lock:
            blob.doc["sessions"] = merge_sessions(list(blob.doc.get("sessions") or []), client_sessions, 200)
            blob.doc["heat"] = merge_by_id(list(blob.doc.get("heat") or []), client_heat, 80)
            blob.doc["favorites"] = merge_favorites(blob.doc.get("favorites") or {}, raw_fav)
            incoming_active = incoming.get("active") if isinstance(incoming.get("active"), dict) else None
            current_active = blob.doc.get("active") if isinstance(blob.doc.get("active"), dict) else None
            live_id = st.get("session_token")
            if incoming_active and live_id and current_active and current_active.get("id") == live_id:
                if incoming_active.get("id") != live_id:
                    incoming_active = None
            if incoming_active and (current_active is None or _ts(incoming_active) >= _ts(current_active)):
                blob.doc["active"] = incoming_active
                restore_active()
            if blob.doc.get("cold") is None and isinstance(incoming.get("cold"), dict):
                blob.doc["cold"] = incoming["cold"]
            await blob.write()

    def session_public(x: dict) -> dict:
        try:
            at = int(float(x.get("at") or 0))
        except (TypeError, ValueError):
            at = 0
        out = {"id": x.get("id") or "", "by": x.get("by") or "", "at": at, "target_f": x.get("target_f")}
        if x.get("minutes") is not None:
            try:
                out["minutes"] = round(float(x["minutes"]), 1)
            except (TypeError, ValueError):
                pass
        if x.get("peak_f") is not None:
            try:
                peak = int(x["peak_f"])
            except (TypeError, ValueError):
                peak = None
            if peak is not None and 50 <= peak <= 230:
                out["peak_f"] = peak
        return out

    @app.get("/api/sessions")
    async def list_sessions(request: Request):
        sess = require(request)
        raw = [x for x in blob.doc.get("sessions") or [] if isinstance(x, dict)]
        rows = [session_public(x) for x in raw]
        rows.sort(key=lambda x: x["at"], reverse=True)
        you = (sess or {}).get("name") or ""
        return {
            "sessions": rows[:100],
            "storage": blob.kind,
            "names": s.names,
            "leaderboard": all_boards(s.names, raw, time.time(), you, s.tz),
        }

    @app.get("/api/vault")
    async def vault_get(request: Request):
        require(request)
        return {"vault": public_vault(blob.doc)}

    @app.post("/api/vault")
    async def vault_post(request: Request):
        require(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        await merge_client_vault(body.get("vault") or {})
        return {"vault": public_vault(blob.doc)}

    @app.post("/api/favorite")
    async def set_favorite(request: Request):
        sess = require(request)
        name = str(sess.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "Pick who you are first")
        body = await request.json()
        if body.get("temp_f") is None:
            await blob.clear_favorite(name)
            return {"ok": True, "favorite_f": None}
        try:
            temp = float(body.get("temp_f"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Bad temperature")
        saved = c_to_f(clamp_target_c(temp))
        await blob.set_favorite(name, saved)
        return {"ok": True, "favorite_f": saved}

    @app.post("/api/cold/dismiss")
    async def dismiss_cold(request: Request):
        require(request)
        await blob.clear_cold()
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
        try:
            notices = await run_notices()
        except Exception as e:
            log.warning("notices failed: %s", type(e).__name__)
            notices = {}
        return {"ok": True, **result, **notices}


    app.state.sauna = st
    app.state.store = store
    app.state.client = client
    app.state.settings = s
    app.state.sched_store = sched_store
    app.state.blob = blob
    app.state.run_due_schedules = run_due_schedules
    app.state.run_notices = run_notices
    app.state.note_reading = note_reading
    app.state.keep_awake = keep_awake
    return app


app = None if _env("SAUNA_NO_AUTOAPP") == "1" else create_app()
