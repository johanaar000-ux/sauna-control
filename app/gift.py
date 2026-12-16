"""Christmas gift gate: Aaron sees the new app until the reveal, then everyone does."""
from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

DEFAULT_REVEAL = "2026-12-25T06:00:00-08:00"
# Notices that did not exist on the page from before the family update.
GIFT_ONLY_TAGS = frozenset({
    "sauna-hot",
    "sauna-ending",
    "sauna-stall",
    "sauna-cold",
    "sauna-missed",
    "sauna-streak",
})


def reveal_at(raw: str | None = None) -> datetime | None:
    """None means already revealed (SAUNA_GIFT_REVEAL=now)."""
    value = (raw if raw is not None else os.environ.get("SAUNA_GIFT_REVEAL", DEFAULT_REVEAL)).strip()
    if not value:
        value = DEFAULT_REVEAL
    if value.lower() == "now":
        return None
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo("America/Los_Angeles"))
    return when


def gift_revealed(raw: str | None = None, now: datetime | None = None) -> bool:
    when = reveal_at(raw)
    if when is None:
        return True
    current = now or datetime.now(when.tzinfo)
    if current.tzinfo is None:
        current = current.replace(tzinfo=when.tzinfo)
    return current.astimezone(when.tzinfo) >= when


def is_aaron(name: str | None) -> bool:
    return (name or "").strip().casefold() == "aaron"


def new_ui_for(name: str | None, revealed: bool | None = None) -> bool:
    if revealed is None:
        revealed = gift_revealed()
    return bool(revealed) or is_aaron(name)


def push_audience(subs: list[dict], tag: str, revealed: bool | None = None) -> list[dict]:
    """Before the reveal, new notice types go only to Aaron. History is unaffected."""
    if revealed is None:
        revealed = gift_revealed()
    if revealed or tag not in GIFT_ONLY_TAGS:
        return list(subs)
    return [s for s in subs if is_aaron(str(s.get("_name") or s.get("name") or ""))]
