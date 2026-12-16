"""Heat-up estimate that can learn from finished sessions.

The fallback is the fixed rule in heat.py (an hour from about 70 F). When real
sessions have been recorded, blend toward the median minutes-per-degree from
those sessions. A few samples only nudge the estimate; three or more trust it.
"""
from __future__ import annotations


def _rates(samples) -> list[float]:
    rates: list[float] = []
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        try:
            gap = float(sample["target_f"]) - float(sample["start_f"])
            minutes = float(sample["minutes"])
        except (KeyError, TypeError, ValueError):
            continue
        if gap >= 15 and 5 <= minutes <= 120:
            rates.append(minutes / gap)
    return rates


def rate_info(samples) -> tuple[float | None, int]:
    """(median minutes per degree F, number of usable samples)."""
    rates = _rates(samples)
    if not rates:
        return None, 0
    rates.sort()
    return rates[len(rates) // 2], len(rates)


def blend_heatup(
    current_f: float | None,
    target_f: float | None,
    samples,
    fallback: float | None,
    max_min: float = 90.0,
) -> float | None:
    if target_f is None:
        return None
    if current_f is not None and target_f - current_f <= 0:
        return 0.0
    if fallback is None:
        fallback = 60.0
    rate, n = rate_info(samples)
    if rate is None or current_f is None or n == 0:
        return fallback
    learned = max(0.0, min(max_min, rate * (target_f - current_f)))
    weight = min(n, 3) / 3
    return (1 - weight) * fallback + weight * learned
