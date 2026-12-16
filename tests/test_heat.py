import os
import time

os.environ["SAUNA_NO_AUTOAPP"] = "1"

from app.heat import heatup_minutes


def test_heatup_minutes_rule():
    assert heatup_minutes(70, 171) == 60
    # warmer start: proportionally less
    half = heatup_minutes(120.5, 171)
    assert 29 < half < 31
    # at or above target: 0
    assert heatup_minutes(171, 171) == 0
    assert heatup_minutes(180, 171) == 0
    # colder than 70: a bit more than an hour, capped at 90
    assert 60 < heatup_minutes(50, 171) < 75
    assert heatup_minutes(-20, 171) == 90
    # unknown current: assume full hour
    assert heatup_minutes(None, 171) == 60
