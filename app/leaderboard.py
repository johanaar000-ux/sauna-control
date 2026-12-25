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
MEDALS = {1: "gold", 2: "silver", 3: "bronze"}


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


def _peak(row: dict) -> int | None:
    """Highest measured temperature for the session. Never the set point."""
    if row.get("peak_f") is None:
        return None
    try:
        peak = int(row["peak_f"])
    except (TypeError, ValueError):
        return None
    if 50 <= peak <= 230:
        return peak
    return None


def format_minutes(mins: float) -> str:
    n = int(round(float(mins) or 0))
    if n <= 0:
        return "0m"
    if n < 60:
        return f"{n}m"
    hours, minutes = divmod(n, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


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


def _score(count: int, minutes: float) -> float:
    return count * 10000 + minutes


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
        parsed.append((name, when, _minutes(raw), _target(raw), _peak(raw)))

    streaks = {n: current_streak(days.get(n) or set(), now_dt.date()) for n in order}
    counts = {n: 0 for n in order}
    minutes = {n: 0.0 for n in order}
    temps: dict[str, list[int]] = {n: [] for n in order}
    peaks: dict[str, list[int]] = {n: [] for n in order}
    hot_hits: dict[tuple[str, int], int] = {}
    for name, when, mins, target, peak in parsed:
        if not _in_period(when, now_dt, period):
            continue
        counts[name] = counts.get(name, 0) + 1
        minutes[name] = minutes.get(name, 0) + mins
        if target is not None:
            temps.setdefault(name, []).append(target)
        if peak is not None:
            peaks.setdefault(name, []).append(peak)
            hot_hits[(name, peak)] = hot_hits.get((name, peak), 0) + 1

    def tie(name: str) -> tuple:
        try:
            place = next(i for i, n in enumerate(order) if n.casefold() == name.casefold())
        except StopIteration:
            place = len(order)
        return (place, name.casefold())

    ranked = sorted(order, key=lambda n: (-counts.get(n, 0), -minutes.get(n, 0), tie(n)))
    you_key = (you or "").strip().casefold()
    peak = max((_score(counts.get(n, 0), minutes.get(n, 0)) for n in order), default=0.0)
    rows = []
    rank = 0
    prev_key = None
    seen_keys: dict[tuple, int] = {}
    for i, name in enumerate(ranked, start=1):
        count = counts.get(name, 0)
        mins = round(minutes.get(name, 0), 1)
        key = (count, mins)
        if key != prev_key:
            rank = i
            prev_key = key
        seen_keys[key] = seen_keys.get(key, 0) + 1
        person_temps = temps.get(name) or []
        person_peaks = peaks.get(name) or []
        hottest = max(person_peaks) if person_peaks else None
        avg_target = int(round(sum(person_temps) / len(person_temps))) if person_temps else None
        medal = MEDALS.get(rank, "") if count > 0 else ""
        progress = int(round(100 * _score(count, mins) / peak)) if peak and count else 0
        rows.append({
            "rank": rank,
            "name": name,
            "count": count,
            "minutes": mins,
            "time_label": format_minutes(mins) if count else "",
            "streak": streaks.get(name, 0),
            "hottest": hottest,
            "avg_target": avg_target,
            "peak_label": f"{hottest}°" if hottest is not None else ("–" if count else ""),
            "progress": progress,
            "idle": count == 0,
            "tied": False,
            "you": bool(you_key) and name.casefold() == you_key,
            "medal": medal,
        })

    for row in rows:
        row["tied"] = seen_keys.get((row["count"], row["minutes"]), 0) > 1

    quiet = all(r["count"] == 0 for r in rows) if rows else True
    highlights: list[dict] = []
    highlight = None
    if not quiet:
        streakers = [r for r in rows if r["streak"] >= 2]
        if streakers:
            best = max(streakers, key=lambda r: (r["streak"], r["count"], -tie(r["name"])[0]))
            days_word = "day" if best["streak"] == 1 else "days"
            item = {
                "kind": "streak",
                "name": best["name"],
                "label": "Longest streak",
                "detail": f"{best['streak']} {days_word}",
                "text": f"Longest streak · {best['name']} · {best['streak']} {days_word}",
            }
            highlights.append(item)
            highlight = {"kind": "streak", "name": best["name"], "text": item["text"]}
        if hot_hits:
            (hot_name, temp), _n = max(hot_hits.items(), key=lambda kv: (kv[0][1], kv[1], -tie(kv[0][0])[0]))
            item = {
                "kind": "hottest",
                "name": hot_name,
                "label": "Hottest steam",
                "detail": f"{temp}°",
                "text": f"Hottest · {hot_name} · {temp}°",
            }
            highlights.append(item)
            if highlight is None:
                highlight = {"kind": "hottest", "name": hot_name, "text": item["text"]}
        timed = [r for r in rows if r["minutes"] > 0]
        if timed:
            best_time = max(timed, key=lambda r: (r["minutes"], r["count"], -tie(r["name"])[0]))
            highlights.append({
                "kind": "time",
                "name": best_time["name"],
                "label": "Most time",
                "detail": best_time["time_label"],
                "text": f"Most time · {best_time['name']} · {best_time['time_label']}",
            })

    return {
        "period": period,
        "quiet": quiet,
        "note": QUIET[period] if quiet else "",
        "highlight": highlight,
        "highlights": highlights,
        "rows": rows,
    }


def all_boards(names, sessions, now, you="", tz_name="America/Los_Angeles") -> dict:
    return {p: build_leaderboard(names, sessions, now, p, you, tz_name) for p in PERIODS}
