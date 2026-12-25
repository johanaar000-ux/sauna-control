"""Measured session temperatures and private visit guesses.

The family page only ever sees one measured peak per session. Timestamped
readings and drop guesses stay on the server and go to stdout for the owner.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

# Record about once a minute. Phone polls can be faster; extra reads still
# raise the session peak, they just do not add another stored point.
RECORD_EVERY_S = 55

# A missed sample is normal (loop is 60s). Two misses in a row is a gap:
# do not invent points, and do not read the jump as a drop.
GAP_MAX_S = 150

# Harvia reports whole °C, about 2°F. One step is noise, not a visit.
STEP_F = 2

# Need a short run of heater-on points before guessing.
MIN_POINTS = 4

# While still climbing toward the target, a steam or door drop is several
# degrees, bigger than one °C step and small sensor jitter.
DROP_HEAT_F = 7

# Near the target the thermostat cycles a few degrees. Demand a deeper dip.
NEAR_TARGET_F = 6
DROP_HOLD_F = 11

# The dip has to happen over a few minutes, not a slow drift.
DROP_WINDOW_S = 240

# After water hits the rocks the heater usually pulls the air back up.
RECOVER_F = 3
RECOVER_WINDOW_S = 600

# Lowering the set point makes the room cool on purpose. Ignore that fall.
TARGET_DROP_F = 2
TARGET_DROP_GRACE_S = 480

TEMP_PREFIX = "SAUNA_TEMP"
VISIT_PREFIX = "SAUNA_VISIT"
SKIP_PREFIX = "SAUNA_TEMP_SKIP"
POWER_PREFIX = "SAUNA_POWER"
KEEP_AWAKE_EVERY_S = 4 * 60


def utc_stamp(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _int(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


def _float(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def clean_reading(raw) -> dict | None:
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        raw = {"t": raw[0], "f": raw[1], "target_f": raw[2], "on": raw[3]}
    if not isinstance(raw, dict):
        return None
    t = _float(raw.get("t"))
    f = _int(raw.get("f"))
    if t is None or f is None:
        return None
    target = _int(raw.get("target_f"))
    on = raw.get("on")
    if isinstance(on, (int, float)) and not isinstance(on, bool):
        on = bool(on)
    else:
        on = bool(on)
    return {"t": t, "f": f, "target_f": target, "on": on}


def compact_reading(reading: dict) -> list:
    return [int(reading["t"]), int(reading["f"]), reading.get("target_f"), 1 if reading.get("on") else 0]


def expand_readings(raw) -> list[dict]:
    out = []
    for item in raw or []:
        reading = clean_reading(item)
        if reading:
            out.append(reading)
    out.sort(key=lambda r: r["t"])
    return out


def measured_peak(readings) -> int | None:
    peak = None
    for reading in expand_readings(readings):
        if not reading["on"]:
            continue
        peak = reading["f"] if peak is None else max(peak, reading["f"])
    return peak


def _on_runs(readings: list[dict]) -> list[list[dict]]:
    """Heater-on stretches. A gap or an off reading starts a new run."""
    runs: list[list[dict]] = []
    current: list[dict] = []
    prev_t = None
    for reading in readings:
        if not reading["on"]:
            if current:
                runs.append(current)
                current = []
            prev_t = None
            continue
        if prev_t is not None and reading["t"] - prev_t > GAP_MAX_S:
            if current:
                runs.append(current)
            current = [reading]
        else:
            current.append(reading)
        prev_t = reading["t"]
    if current:
        runs.append(current)
    return runs


def _target_fell(run: list[dict], start: int, end: int) -> bool:
    base = run[start].get("target_f")
    if base is None:
        return False
    for reading in run[start : end + 1]:
        target = reading.get("target_f")
        if target is not None and target <= base - TARGET_DROP_F:
            return True
    return False


def _cooling_after_target_drop(run: list[dict], peak_i: int) -> bool:
    """True when the set point was lowered recently, so a fall is expected."""
    peak = run[peak_i]
    peak_tgt = peak.get("target_f")
    if peak_tgt is None:
        return False
    for reading in run[: peak_i + 1]:
        if peak["t"] - reading["t"] > TARGET_DROP_GRACE_S:
            continue
        tgt = reading.get("target_f")
        if tgt is not None and peak_tgt <= tgt - TARGET_DROP_F:
            return True
    return False


def _threshold(peak: dict) -> int:
    target = peak.get("target_f")
    if target is not None and peak["f"] >= target - NEAR_TARGET_F:
        return DROP_HOLD_F
    return DROP_HEAT_F


def detect_visits(readings) -> list[dict]:
    """Guess visits from measured drops while the heater is on.

    Each reading is {t, f, target_f, on} or a compact [t, f, target_f, on].
    Returns [{start, end, drop_f, peak_f, low_f}, ...]. Gaps, noise, thermostat
    cycling, a lowered target, and the heater turning off are not visits.
    """
    points = expand_readings(readings)
    visits: list[dict] = []
    for run in _on_runs(points):
        if len(run) < MIN_POINTS:
            continue
        i = 1
        while i < len(run) - 1:
            peak_i = i
            # Walk to a local high so the drop is measured from the crest.
            while peak_i + 1 < len(run) and run[peak_i + 1]["f"] >= run[peak_i]["f"]:
                peak_i += 1
            peak = run[peak_i]
            window_end = peak_i
            low_i = peak_i
            j = peak_i + 1
            while j < len(run) and run[j]["t"] - peak["t"] <= DROP_WINDOW_S:
                if run[j]["f"] < run[low_i]["f"]:
                    low_i = j
                window_end = j
                j += 1
            drop = peak["f"] - run[low_i]["f"]
            if (
                low_i > peak_i
                and drop >= _threshold(peak)
                and drop > STEP_F
                and not _target_fell(run, peak_i, low_i)
                and not _cooling_after_target_drop(run, peak_i)
            ):
                end_t = run[low_i]["t"]
                recover_until = run[low_i]["t"] + RECOVER_WINDOW_S
                k = low_i + 1
                while k < len(run) and run[k]["t"] <= recover_until:
                    if _target_fell(run, peak_i, k):
                        break
                    if run[k]["f"] >= run[low_i]["f"] + RECOVER_F:
                        end_t = run[k]["t"]
                    k += 1
                visits.append({
                    "start": peak["t"],
                    "end": end_t,
                    "drop_f": drop,
                    "peak_f": peak["f"],
                    "low_f": run[low_i]["f"],
                })
                # Skip through this dip so one throw is one guess.
                i = max(low_i, peak_i + 1)
                continue
            i = peak_i + 1 if peak_i >= i else i + 1
    visits.sort(key=lambda v: v["start"])
    return visits


def temp_log_line(sid: str, reading: dict) -> str:
    payload = {
        "sid": str(sid),
        "ts": utc_stamp(reading["t"]),
        "f": int(reading["f"]),
        "target_f": reading.get("target_f"),
        "on": bool(reading.get("on")),
    }
    return TEMP_PREFIX + " " + json.dumps(payload, separators=(",", ":"), sort_keys=True)


def visit_log_line(sid: str, kind: str, **fields) -> str:
    payload = {"sid": str(sid), "kind": kind, **fields}
    return VISIT_PREFIX + " " + json.dumps(payload, separators=(",", ":"), sort_keys=True)


def skip_log_line(reason: str, **fields) -> str:
    payload = {"reason": reason, **fields}
    return SKIP_PREFIX + " " + json.dumps(payload, separators=(",", ":"), sort_keys=True)


def power_log_line(on: bool) -> str:
    return POWER_PREFIX + " " + json.dumps({"on": bool(on)}, separators=(",", ":"))


def emit(line: str) -> None:
    print(line, file=sys.stdout, flush=True)
