"""One family notebook for schedules, push subscriptions, turn-on history,
heat-up samples, and favorites.

Render's free web service forgets its disk whenever it sleeps. This module
keeps the notebook in a JSON file anyway (so a restart that keeps the disk,
and local demo, remember it) and lets each phone send its copy back when the
server wakes up empty. Optional Supabase (SUPABASE_URL + SUPABASE_SERVICE_KEY,
table sauna_state) remembers even if no phone opens. Do not point that at the
Piper project.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

import httpx

log = logging.getLogger("sauna.persist")

SCHEDULE_STATUSES = {"pending", "started", "missed", "failed", "skipped", "cancelled"}


def empty_doc() -> dict:
    return {
        "push": {},
        "schedules": {},
        "sessions": [],
        "heat": [],
        "favorites": {},
        "active": None,
        "cold": None,
        "traces": {},
        "updated_at": 0,
    }


def normalize_doc(raw) -> dict:
    doc = empty_doc()
    if not isinstance(raw, dict):
        return doc
    if isinstance(raw.get("push"), dict):
        doc["push"] = {str(k): v for k, v in raw["push"].items() if isinstance(v, dict)}
    if isinstance(raw.get("schedules"), dict):
        doc["schedules"] = {str(k): v for k, v in raw["schedules"].items() if isinstance(v, dict)}
    for key in ("sessions", "heat"):
        if isinstance(raw.get(key), list):
            doc[key] = [x for x in raw[key] if isinstance(x, dict)][-400:]
    if isinstance(raw.get("favorites"), dict):
        doc["favorites"] = {str(k)[:30]: v for k, v in raw["favorites"].items() if isinstance(v, dict)}
    if isinstance(raw.get("active"), dict):
        doc["active"] = raw["active"]
    if isinstance(raw.get("cold"), dict):
        doc["cold"] = raw["cold"]
    if isinstance(raw.get("traces"), dict):
        traces = {}
        for sid, item in raw["traces"].items():
            if isinstance(item, dict):
                traces[str(sid)[:40]] = {
                    "readings": [x for x in (item.get("readings") or []) if isinstance(x, (list, dict))][-80:],
                    "logged": [str(x)[:40] for x in (item.get("logged") or [])][-20:],
                }
        doc["traces"] = traces
    try:
        doc["updated_at"] = float(raw.get("updated_at") or 0)
    except (TypeError, ValueError):
        doc["updated_at"] = 0
    return doc


def public_session(item: dict) -> dict:
    """Session fields a phone may keep. Readings and visit guesses stay off."""
    out = {
        "id": item.get("id") or "",
        "by": item.get("by") or "",
        "at": item.get("at"),
        "target_f": item.get("target_f"),
        "updated_at": item.get("updated_at"),
    }
    if item.get("start_f") is not None:
        out["start_f"] = item.get("start_f")
    if item.get("minutes") is not None:
        out["minutes"] = item.get("minutes")
    if item.get("peak_f") is not None:
        out["peak_f"] = item.get("peak_f")
    if item.get("dev"):
        out["dev"] = item.get("dev")
    return out


def public_vault(doc: dict) -> dict:
    """What a phone is allowed to keep. Push endpoints stay on the server."""
    schedules = [dict(x) for x in doc.get("schedules", {}).values() if isinstance(x, dict)]
    schedules.sort(key=lambda x: float(x.get("ready_at") or 0))
    sessions = [public_session(x) for x in doc.get("sessions", []) if isinstance(x, dict)]
    return {
        "schedules": schedules[-40:],
        "sessions": sessions[-200:],
        "heat": [dict(x) for x in doc.get("heat", [])][-80:],
        "favorites": {k: dict(v) for k, v in (doc.get("favorites") or {}).items() if isinstance(v, dict)},
        "active": dict(doc["active"]) if isinstance(doc.get("active"), dict) else None,
        "cold": dict(doc["cold"]) if isinstance(doc.get("cold"), dict) else None,
        "updated_at": doc.get("updated_at") or 0,
    }


def _newer(a, b) -> bool:
    """True when a should replace b."""
    try:
        return float((a or {}).get("updated_at") or 0) >= float((b or {}).get("updated_at") or 0)
    except (TypeError, ValueError):
        return False


def merge_by_id(server: list[dict], client: list[dict], limit: int) -> list[dict]:
    by_id: dict[str, dict] = {}
    for item in server:
        sid = str(item.get("id") or "")
        if sid:
            by_id[sid] = dict(item)
    for item in client:
        sid = str(item.get("id") or "")
        if not sid:
            continue
        cur = by_id.get(sid)
        if cur is None or _newer(item, cur):
            by_id[sid] = dict(item)
    items = list(by_id.values())
    items.sort(key=lambda x: float(x.get("at") or x.get("ready_at") or x.get("updated_at") or 0))
    return items[-limit:]


def sanitize_schedule(raw, now: float | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    sid = str(raw.get("id") or "")
    if not sid or len(sid) > 40 or any(c not in "abcdefABCDEF0123456789_-" for c in sid):
        return None
    try:
        ready = float(raw.get("ready_at"))
        target = int(raw.get("target_f"))
    except (TypeError, ValueError):
        return None
    now = time.time() if now is None else now
    if not (now - 14 * 86400 < ready < now + 21 * 86400):
        return None
    if not 100 <= target <= 220:
        return None
    status = str(raw.get("status") or "pending")
    if status == "starting":
        status = "pending"
    if status not in SCHEDULE_STATUSES:
        status = "pending"
    repeat = "weekly" if raw.get("repeat") == "weekly" else ""
    try:
        updated = float(raw.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated = 0
    item = {
        "id": sid,
        "ready_at": ready,
        "target_f": target,
        "created_by": str(raw.get("created_by") or "")[:30],
        "created_dev": str(raw.get("created_dev") or "")[:40],
        "status": status,
        "note": str(raw.get("note") or "")[:120],
        "repeat": repeat,
        "alert": str(raw.get("alert") or "")[:20],
        "alert_note": str(raw.get("alert_note") or "")[:120],
        "created_at": float(raw.get("created_at") or updated or now),
        "updated_at": updated,
    }
    if item["alert"] not in ("", "missed", "failed"):
        item["alert"] = ""
    for key in ("weekday", "hour", "minute"):
        if raw.get(key) is not None:
            try:
                item[key] = int(raw[key])
            except (TypeError, ValueError):
                pass
    return item


def sanitize_session(raw, now: float | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    sid = str(raw.get("id") or "")
    if not sid or len(sid) > 40:
        return None
    try:
        at = float(raw.get("at"))
        target = int(raw.get("target_f")) if raw.get("target_f") is not None else None
        updated = float(raw.get("updated_at") or at)
    except (TypeError, ValueError):
        return None
    now = time.time() if now is None else now
    if not (now - 400 * 86400 < at < now + 86400):
        return None
    item = {
        "id": sid,
        "by": str(raw.get("by") or "Someone")[:30],
        "at": at,
        "target_f": target,
        "updated_at": updated,
    }
    if raw.get("start_f") is not None:
        try:
            item["start_f"] = float(raw["start_f"])
        except (TypeError, ValueError):
            pass
    if raw.get("minutes") is not None:
        try:
            minutes = float(raw["minutes"])
        except (TypeError, ValueError):
            minutes = None
        if minutes is not None and 0 <= minutes <= 240:
            item["minutes"] = round(minutes, 1)
    if raw.get("peak_f") is not None:
        try:
            peak = int(raw["peak_f"])
        except (TypeError, ValueError):
            peak = None
        if peak is not None and 50 <= peak <= 230:
            item["peak_f"] = peak
    return item


def merge_sessions(server: list[dict], client: list[dict], limit: int) -> list[dict]:
    """Merge session rows. Keep the highest measured peak; never take traces."""
    cleaned_server = []
    for raw in server:
        item = sanitize_session(raw) if isinstance(raw, dict) else None
        if item:
            if raw.get("dev"):
                item["dev"] = str(raw.get("dev") or "")[:40]
            cleaned_server.append(item)
        elif isinstance(raw, dict) and raw.get("id"):
            kept = dict(raw)
            for key in ("readings", "visits", "trace", "traces"):
                kept.pop(key, None)
            cleaned_server.append(kept)
    cleaned_client = []
    for raw in client:
        item = sanitize_session(raw) if isinstance(raw, dict) else None
        if item:
            cleaned_client.append(item)
    merged = merge_by_id(cleaned_server, cleaned_client, limit)
    peaks: dict[str, int] = {}
    for raw in list(server) + list(client):
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("id") or "")
        if not sid or raw.get("peak_f") is None:
            continue
        try:
            peak = int(raw["peak_f"])
        except (TypeError, ValueError):
            continue
        if 50 <= peak <= 230:
            peaks[sid] = max(peaks.get(sid, peak), peak)
    out = []
    for item in merged:
        sid = str(item.get("id") or "")
        if sid in peaks:
            item["peak_f"] = peaks[sid]
        for key in ("readings", "visits", "trace", "traces"):
            item.pop(key, None)
        out.append(item)
    return out


def sanitize_heat(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        start_f = float(raw["start_f"])
        target_f = float(raw["target_f"])
        minutes = float(raw["minutes"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (5 <= minutes <= 120 and target_f > start_f + 10):
        return None
    return {
        "id": str(raw.get("id") or "")[:40] or f"{int(start_f)}-{int(target_f)}-{int(minutes)}",
        "start_f": start_f,
        "target_f": target_f,
        "minutes": minutes,
        "at": float(raw.get("at") or 0),
        "updated_at": float(raw.get("updated_at") or raw.get("at") or 0),
    }


def sanitize_favorite(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        temp = int(raw["temp_f"])
        updated = float(raw.get("updated_at") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if not 100 <= temp <= 220:
        return None
    return {"temp_f": temp, "updated_at": updated}


def merge_favorites(server: dict, client: dict) -> dict:
    out = {k: dict(v) for k, v in (server or {}).items() if isinstance(v, dict)}
    for name, raw in (client or {}).items():
        fav = sanitize_favorite(raw)
        if not fav:
            continue
        key = str(name)[:30]
        if key not in out or _newer(fav, out[key]):
            out[key] = fav
    return out


class Blob:
    kind = "memory"

    def __init__(self) -> None:
        self.doc = empty_doc()
        self.lock = asyncio.Lock()

    async def load(self) -> None:
        return None

    async def write(self) -> None:
        """Persist doc. Caller holds self.lock."""
        self.doc["updated_at"] = time.time()

    async def stamp_session_minutes(self, sid: str, minutes: float) -> None:
        async with self.lock:
            for item in self.doc.get("sessions") or []:
                if isinstance(item, dict) and item.get("id") == sid:
                    item["minutes"] = round(max(0.0, float(minutes)), 1)
                    item["updated_at"] = time.time()
                    break
            await self.write()

    async def add_session(self, item: dict) -> None:
        async with self.lock:
            self.doc["sessions"].append(dict(item))
            self.doc["sessions"] = self.doc["sessions"][-200:]
            self.doc["active"] = {
                "id": item.get("id"),
                "by": item.get("by") or "",
                "at": item.get("at"),
                "target_f": item.get("target_f"),
                "start_f": item.get("start_f"),
                "dev": item.get("dev") or "",
                "hot_sent": False,
                "ending_sent": False,
                "stall_sent": False,
                "cold_sent": False,
                "updated_at": time.time(),
            }
            self.doc["cold"] = None
            sid = str(item.get("id") or "")
            if sid:
                traces = self.doc.setdefault("traces", {})
                traces[sid] = {"readings": [], "logged": []}
                self._trim_traces()
            await self.write()

    def _trim_traces(self) -> None:
        traces = self.doc.get("traces")
        if not isinstance(traces, dict):
            self.doc["traces"] = {}
            return
        keep = {str(x.get("id") or "") for x in (self.doc.get("sessions") or []) if isinstance(x, dict)}
        active = self.doc.get("active") if isinstance(self.doc.get("active"), dict) else None
        if active and active.get("id"):
            keep.add(str(active["id"]))
        for sid in list(traces):
            if sid not in keep:
                traces.pop(sid, None)
        if len(traces) > 40:
            extra = list(traces)[:-40]
            for sid in extra:
                traces.pop(sid, None)

    async def note_peak(self, sid: str, peak_f: int) -> None:
        async with self.lock:
            changed = False
            for item in self.doc.get("sessions") or []:
                if isinstance(item, dict) and item.get("id") == sid:
                    old = item.get("peak_f")
                    try:
                        old_n = int(old) if old is not None else None
                    except (TypeError, ValueError):
                        old_n = None
                    if old_n is None or int(peak_f) > old_n:
                        item["peak_f"] = int(peak_f)
                        item["updated_at"] = time.time()
                        changed = True
                    break
            active = self.doc.get("active")
            if isinstance(active, dict) and active.get("id") == sid:
                old = active.get("peak_f")
                try:
                    old_n = int(old) if old is not None else None
                except (TypeError, ValueError):
                    old_n = None
                if old_n is None or int(peak_f) > old_n:
                    active["peak_f"] = int(peak_f)
                    active["updated_at"] = time.time()
                    changed = True
            if changed:
                await self.write()

    async def add_reading(self, sid: str, reading: list) -> list:
        async with self.lock:
            traces = self.doc.setdefault("traces", {})
            item = traces.get(sid)
            if not isinstance(item, dict):
                item = {"readings": [], "logged": []}
                traces[sid] = item
            readings = list(item.get("readings") or [])
            readings.append(list(reading))
            item["readings"] = readings[-80:]
            self._trim_traces()
            await self.write()
            return list(item["readings"])

    def trace_for(self, sid: str) -> dict:
        traces = self.doc.get("traces") if isinstance(self.doc.get("traces"), dict) else {}
        item = traces.get(sid)
        if not isinstance(item, dict):
            return {"readings": [], "logged": []}
        return {
            "readings": list(item.get("readings") or []),
            "logged": list(item.get("logged") or []),
        }

    async def mark_visit_logged(self, sid: str, key: str) -> None:
        async with self.lock:
            traces = self.doc.setdefault("traces", {})
            item = traces.get(sid)
            if not isinstance(item, dict):
                item = {"readings": [], "logged": []}
                traces[sid] = item
            logged = list(item.get("logged") or [])
            if key not in logged:
                logged.append(key)
                item["logged"] = logged[-20:]
                await self.write()

    async def mark_active(self, **flags) -> None:
        async with self.lock:
            active = self.doc.get("active")
            if not isinstance(active, dict):
                return
            active.update(flags)
            active["updated_at"] = time.time()
            await self.write()

    async def set_cold(self, cold: dict) -> None:
        async with self.lock:
            self.doc["cold"] = dict(cold)
            self.doc["active"] = None
            await self.write()

    async def clear_active(self) -> None:
        async with self.lock:
            self.doc["active"] = None
            await self.write()

    async def clear_cold(self) -> None:
        async with self.lock:
            self.doc["cold"] = None
            await self.write()

    async def add_heat(self, sample: dict) -> None:
        async with self.lock:
            self.doc["heat"].append(dict(sample))
            self.doc["heat"] = self.doc["heat"][-80:]
            await self.write()

    async def set_favorite(self, name: str, temp_f: int) -> None:
        async with self.lock:
            self.doc["favorites"][name] = {"temp_f": int(temp_f), "updated_at": time.time()}
            await self.write()

    async def clear_favorite(self, name: str) -> None:
        async with self.lock:
            self.doc["favorites"].pop(name, None)
            await self.write()


class MemoryBlob(Blob):
    kind = "memory"


class FileBlob(Blob):
    kind = "file"

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = Path(path)
        self._read_file()

    def _read_file(self) -> None:
        try:
            if self.path.exists():
                self.doc = normalize_doc(json.loads(self.path.read_text()))
        except (OSError, ValueError) as e:
            log.warning("state file unreadable, starting empty: %s", e)
            self.doc = empty_doc()

    async def load(self) -> None:
        async with self.lock:
            self._read_file()

    async def write(self) -> None:
        self.doc["updated_at"] = time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.doc))
        os.replace(tmp, self.path)


class SupabaseBlob(Blob):
    """One row (id = family) in a jsonb table. See README for the SQL."""

    kind = "supabase"

    def __init__(self, url: str, key: str, table: str, http: httpx.AsyncClient) -> None:
        super().__init__()
        self.base = f"{url.rstrip('/')}/rest/v1/{table}"
        self.http = http
        self.h = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

    async def load(self) -> None:
        try:
            r = await self.http.get(self.base, headers=self.h, params={"select": "doc", "id": "eq.family"})
            if r.status_code >= 400:
                log.warning("supabase state read HTTP %s", r.status_code)
                return
            rows = r.json()
            if rows and isinstance(rows[0].get("doc"), dict):
                async with self.lock:
                    self.doc = normalize_doc(rows[0]["doc"])
        except (httpx.HTTPError, ValueError) as e:
            log.warning("supabase state read failed: %s", type(e).__name__)

    async def write(self) -> None:
        self.doc["updated_at"] = time.time()
        row = {"id": "family", "doc": self.doc}
        r = await self.http.post(
            self.base, headers={**self.h, "Prefer": "resolution=merge-duplicates"}, json=row
        )
        r.raise_for_status()


class PushView:
    """MemoryStore-compatible view over blob['push']."""

    def __init__(self, blob: Blob) -> None:
        self.blob = blob

    @property
    def kind(self) -> str:
        return self.blob.kind

    @property
    def items(self) -> dict:
        return self.blob.doc["push"]

    async def all(self) -> list[dict]:
        return list(self.items.values())

    async def put(self, sub: dict) -> None:
        async with self.blob.lock:
            self.blob.doc["push"][sub["endpoint"]] = sub
            await self.blob.write()

    async def delete(self, endpoint: str) -> None:
        async with self.blob.lock:
            self.blob.doc["push"].pop(endpoint, None)
            await self.blob.write()


class SchedView:
    """MemoryScheduleStore-compatible view over blob['schedules']."""

    def __init__(self, blob: Blob) -> None:
        self.blob = blob

    @property
    def kind(self) -> str:
        return self.blob.kind

    @property
    def items(self) -> dict:
        return self.blob.doc["schedules"]

    async def list(self) -> list[dict]:
        return sorted((dict(x) for x in self.items.values()), key=lambda x: float(x.get("ready_at") or 0))

    async def put(self, item: dict) -> None:
        async with self.blob.lock:
            self.blob.doc["schedules"][item["id"]] = dict(item)
            await self.blob.write()

    async def get(self, sid: str) -> dict | None:
        item = self.items.get(sid)
        return dict(item) if item else None


def make_blob(settings, http: httpx.AsyncClient) -> Blob:
    url = getattr(settings, "supabase_url", "") or ""
    key = getattr(settings, "supabase_key", "") or ""
    if url and key:
        table = getattr(settings, "state_table", "") or "sauna_state"
        return SupabaseBlob(url, key, table, http)
    data_dir = getattr(settings, "data_dir", "") or ""
    if os.environ.get("PYTEST_CURRENT_TEST") and not data_dir:
        return MemoryBlob()
    root = Path(data_dir) if data_dir else Path("data")
    return FileBlob(root / "sauna-state.json")
