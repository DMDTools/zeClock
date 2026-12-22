"""Tests for the gradual sunrise/sunset brightness transition."""

from pathlib import Path

from zeclock.backend_config import load_config
from zeclock.brightness_scheduler import BrightnessScheduler, SunData


def _scheduler(
    day: "int | None" = 80, night: "int | None" = 20, minutes: int = 30
) -> BrightnessScheduler:
    s = BrightnessScheduler(
        latitude=45.0,
        longitude=5.0,
        sunrise_brightness=day,
        sunset_brightness=night,
        sun_transition_minutes=minutes,
    )
    # Sunrise 06:30, sunset 18:00
    s._sun_data = SunData(6, 30, 18, 0)
    return s


def test_plateaus():
    s = _scheduler()
    assert s._compute_sun_brightness(3, 0) == 20
    assert s._compute_sun_brightness(12, 0) == 80
    assert s._compute_sun_brightness(22, 0) == 20


def test_sunrise_ramp_bounds_and_midpoint():
    s = _scheduler()
    assert s._compute_sun_brightness(6, 15) == 20  # start of ramp
    assert s._compute_sun_brightness(6, 30) == 50  # midpoint
    assert s._compute_sun_brightness(6, 45) == 80  # end of ramp


def test_sunrise_ramp_is_monotonic():
    s = _scheduler()
    values = [s._compute_sun_brightness(6, m) for m in range(15, 46)]
    assert values == sorted(values)


def test_sunset_ramp_goes_down():
    s = _scheduler()
    assert s._compute_sun_brightness(17, 45) == 80
    assert s._compute_sun_brightness(18, 0) == 50
    assert s._compute_sun_brightness(18, 15) == 20


def test_zero_transition_is_instant():
    s = _scheduler(minutes=0)
    assert s._compute_sun_brightness(6, 29) == 20
    assert s._compute_sun_brightness(6, 30) == 80


def test_zero_percent_night_is_kept():
    s = _scheduler(night=0)
    assert s._compute_sun_brightness(3, 0) == 0
    assert s._compute_sun_brightness(18, 15) == 0


def test_only_night_configured_keeps_legacy_none_for_day():
    s = _scheduler(day=None, night=10)
    assert s._compute_sun_brightness(3, 0) == 10
    assert s._compute_sun_brightness(12, 0) is None


def test_config_sun_transition_minutes(tmp_path: Path):
    ini = tmp_path / "zeclock.ini"
    ini.write_text("[brightness_schedule]\nsun_transition_minutes = 500\n")
    assert (
        load_config(config_path=ini).brightness_schedule.sun_transition_minutes == 120
    )
