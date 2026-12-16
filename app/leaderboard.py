"""Family leaderboard from session history.

Counts and minutes are for the chosen range. The streak is the current run of
days, from every session, so it stays meaningful on Week and Month.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PERIODS = ("week", "month", "all")
QUIET = {
    "week": "No steam yet this week.",
    "month": "No steam yet this month.",
    "all": "No steam yet.",
}


def _local(ts: float, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(float(ts), tz)


def _minutes(row: dict) -> float:
    try:
        return max(0.0, float(row.get("minutes") or 0))
    except (TypeError, ValueError):
        return 0.0


def _target(row: dict) -> int | None:
    if row.get("target_f") is None:
        return None
    try:
        return int(row["target_f"])
    except (TypeError, ValueError):
        return None


def current_streak(days: set, today) -> int:
    cursor = today
    if cursor not in days:
        cursor = today - timedelta(days=1)
        if cursor not in days:
            return 0
    n = 0
    while cursor in days:
        n += 1
        cursor -= timedelta(days=1)
    return n


def _in_period(when: datetime, now: datetime, period: str) -> bool:
    if period == "all":
        return True
    if period == "week":
        return (now - when).total_seconds() <= 7 * 86400
    return when.year == now.year and when.month == now.month


def build_leaderboard(
    names: list[str],
    sessions: list[dict],
    now: float,
    period: str = "week",
    you: str = "",
    tz_name: str = "America/Los_Angeles",
) -> dict:
    if period not in PERIODS:
        period = "week"
    tz = ZoneInfo(tz_name)
    now_dt = _local(now, tz)
    order: list[str] = []
    seen: set[str] = set()
    for raw in list(names) + [str(s.get("by") or "") for s in sessions if isinstance(s, dict)]:
        name = str(raw or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        order.append(name)

    def canon(name: str) -> str:
        key = name.casefold()
        for known in order:
            if known.casefold() == key:
                return known
        return name

    days: dict[str, set] = {n: set() for n in order}
    parsed = []
    for raw in sessions:
        if not isinstance(raw, dict):
            continue
        name = canon(str(raw.get("by") or "").strip() or "Someone")
        if name not in days:
            days[name] = set()
            order.append(name)
        try:
            when = _local(float(raw.get("at") or 0), tz)
        except (TypeError, ValueError):
            continue
        days[name].add(when.date())
        parsed.append((name, when, _minutes(raw), _target(raw)))

    streaks = {n: current_streak(days.get(n) or set(), now_dt.date()) for n in order}
    counts = {n: 0 for n in order}
    minutes = {n: 0.0 for n in order}
    hot_hits: dict[tuple[str, int], int] = {}
    for name, when, mins, target in parsed:
        if not _in_period(when, now_dt, period):
            continue
        counts[name] = counts.get(name, 0) + 1
        minutes[name] = minutes.get(name, 0) + mins
        if target is not None:
            hot_hits[(name, target)] = hot_hits.get((name, target), 0) + 1

    def tie(name: str) -> tuple:
        try:
            place = next(i for i, n in enumerate(order) if n.casefold() == name.casefold())
        except StopIteration:
            place = len(order)
        return (place, name.casefold())

    ranked = sorted(order, key=lambda n: (-counts.get(n, 0), -minutes.get(n, 0), tie(n)))
    you_key = (you or "").strip().casefold()
    rows = []
    for i, name in enumerate(ranked, start=1):
        count = counts.get(name, 0)
        medal = ""
        if count > 0 and i == 1:
            medal = "gold"
        elif count > 0 and i == 2:
            medal = "silver"
        elif count > 0 and i == 3:
            medal = "bronze"
        rows.append({
            "rank": i,
            "name": name,
            "count": count,
            "minutes": round(minutes.get(name, 0), 1),
            "streak": streaks.get(name, 0),
            "you": bool(you_key) and name.casefold() == you_key,
            "medal": medal,
        })

    quiet = all(r["count"] == 0 for r in rows) if rows else True
    highlight = None
    if not quiet:
        streakers = [r for r in rows if r["streak"] >= 2]
        if streakers:
            best = max(streakers, key=lambda r: (r["streak"], r["count"], -tie(r["name"])[0]))
            days_word = "day" if best["streak"] == 1 else "days"
            highlight = {
                "kind": "streak",
                "name": best["name"],
                "text": f"Longest streak · {best['name']} · {best['streak']} {days_word}",
            }
        elif hot_hits:
            (name, temp), _n = max(hot_hits.items(), key=lambda kv: (kv[0][1], kv[1], -tie(kv[0][0])[0]))
            highlight = {"kind": "hottest", "name": name, "text": f"Hottest · {name} · {temp}°"}

    return {
        "period": period,
        "quiet": quiet,
        "note": QUIET[period] if quiet else "",
        "highlight": highlight,
        "rows": rows,
    }


def all_boards(names, sessions, now, you="", tz_name="America/Los_Angeles") -> dict:
    return {p: build_leaderboard(names, sessions, now, p, you, tz_name) for p in PERIODS}
