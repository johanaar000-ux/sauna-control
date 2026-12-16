"""Scheduled sauna sessions.

A schedule says: "be hot by <ready_at> at <target_f>". The server starts the
heater early enough, using the heat-up estimate.

Storage:
- MemoryScheduleStore: lost when the service restarts or sleeps (Render free).
- SupabaseScheduleStore: survives restarts (needs SUPABASE_URL + SUPABASE_SERVICE_KEY).
"""
from __future__ import annotations

import secrets
import time

import httpx

ACTIVE = ("pending", "starting")


def new_schedule(ready_at: float, target_f: int, by: str, dev: str) -> dict:
    return {
        "id": secrets.token_hex(6),
        "ready_at": float(ready_at),
        "target_f": int(target_f),
        "created_by": by or "",
        "created_dev": dev or "",
        "status": "pending",
        "note": "",
        "created_at": time.time(),
    }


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
