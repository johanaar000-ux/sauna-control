"""Scheduled sauna sessions.

A schedule says: "be hot by <ready_at> at <target_f>". The server starts the
heater early enough, using the heat-up estimate. repeat "weekly" keeps the
same local weekday and time (SAUNA_TZ) and rolls forward after each run.

Storage of the live app is the family notebook in persist.py (JSON file, phone
copy, optional Supabase). MemoryScheduleStore and SupabaseScheduleStore remain
for tests and the older per-table setup.
"""
from __future__ import annotations

import secrets
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

ACTIVE = ("pending", "starting")


def stamp_weekly(item: dict, tz: str) -> None:
    """Remember the local weekday and clock time of ready_at."""
    d = datetime.fromtimestamp(float(item["ready_at"]), ZoneInfo(tz))
    item["weekday"] = d.weekday()
    item["hour"] = d.hour
    item["minute"] = d.minute


def next_weekly_ts(weekday: int, hour: int, minute: int, tz: str, after: float) -> float:
    """Next occurrence of this local time, strictly after `after`."""
    zone = ZoneInfo(tz)
    start = datetime.fromtimestamp(after, zone)
    for add in range(0, 14):
        day = (start + timedelta(days=add)).date()
        if day.weekday() != int(weekday):
            continue
        cand = datetime(day.year, day.month, day.day, int(hour), int(minute), tzinfo=zone)
        if cand.timestamp() > after + 60:
            return cand.timestamp()
    return after + 7 * 86400


def roll_weekly(item: dict, tz: str, after: float | None = None) -> dict:
    """Move a weekly schedule to the following week and set it pending.

    Heat-up starts before ready_at, so the occurrence we just ran may still be
    a few minutes in the future. Skip that one and take the next week.
    """
    after = time.time() if after is None else after
    if item.get("weekday") is None or item.get("hour") is None or item.get("minute") is None:
        stamp_weekly(item, tz)
    anchor = max(after, float(item.get("ready_at") or 0))
    item["ready_at"] = next_weekly_ts(int(item["weekday"]), int(item["hour"]), int(item["minute"]), tz, anchor)
    item["status"] = "pending"
    item["note"] = ""
    item.pop("starting_at", None)
    item["updated_at"] = time.time()
    return item


def new_schedule(ready_at: float, target_f: int, by: str, dev: str, repeat: str = "", tz: str = "America/Los_Angeles") -> dict:
    item = {
        "id": secrets.token_hex(6),
        "ready_at": float(ready_at),
        "target_f": int(target_f),
        "created_by": by or "",
        "created_dev": dev or "",
        "status": "pending",
        "note": "",
        "repeat": "weekly" if repeat == "weekly" else "",
        "alert": "",
        "alert_note": "",
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    if item["repeat"] == "weekly":
        stamp_weekly(item, tz)
    return item


class MemoryScheduleStore:
    kind = "memory"

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    async def list(self) -> list[dict]:
        return sorted((dict(x) for x in self.items.values()), key=lambda x: x["ready_at"])

    async def put(self, item: dict) -> None:
        self.items[item["id"]] = dict(item)

    async def get(self, sid: str) -> dict | None:
        x = self.items.get(sid)
        return dict(x) if x else None


class SupabaseScheduleStore:
    kind = "supabase"

    def __init__(self, url: str, key: str, table: str, http: httpx.AsyncClient) -> None:
        self.base = f"{url}/rest/v1/{table}"
        self.http = http
        self.h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    async def list(self) -> list[dict]:
        # Only recent rows matter; keep the payload small.
        cutoff = time.time() - 2 * 86400
        r = await self.http.get(
            self.base,
            headers=self.h,
            params={"select": "*", "ready_at": f"gte.{cutoff}", "order": "ready_at.asc"},
        )
        r.raise_for_status()
        return r.json()

    async def put(self, item: dict) -> None:
        r = await self.http.post(
            self.base, headers={**self.h, "Prefer": "resolution=merge-duplicates"}, json=item
        )
        r.raise_for_status()

    async def get(self, sid: str) -> dict | None:
        r = await self.http.get(self.base, headers=self.h, params={"select": "*", "id": f"eq.{sid}"})
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
