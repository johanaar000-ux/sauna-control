"""Heat-up time estimate.

Aaron: "It takes an hour to heat up from 70 ish." So from SAUNA_HEATUP_REF_F (70 F)
to the target takes SAUNA_SESSION_MINUTES (60). Warmer starts take proportionally
less, colder starts a bit more. Linear in the temperature gap.
"""
from __future__ import annotations


def heatup_minutes(
    current_f: float | None,
    target_f: float | None,
    full_min: float = 60.0,
    ref_f: float = 70.0,
    max_min: float = 90.0,
) -> float | None:
    if target_f is None:
        return None
    if current_f is None:
        return full_min
    gap_full = max(target_f - ref_f, 20.0)  # avoid tiny/negative span for low targets
    gap = target_f - current_f
    if gap <= 0:
        return 0.0
    return max(0.0, min(max_min, full_min * gap / gap_full))
