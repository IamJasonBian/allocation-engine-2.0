import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "kalshi_weather", Path(__file__).parent.parent / "scripts" / "kalshi_weather.py")
kw = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = kw
_spec.loader.exec_module(kw)

AT = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
CITY = kw.City("Test", {"KAAA": 1.0, "KBBB": 0.0, "KCCC": -1.0}, quorum=2)


def _obs(station, temp_c, minutes_before=5):
    return kw.Obs(station, AT - timedelta(minutes=minutes_before), temp_c, 0.0, 0.0)


def test_full_membership_is_the_plain_mean():
    obs = [_obs("KAAA", 11.0), _obs("KBBB", 10.0), _obs("KCCC", 9.0)]
    assert kw.proxy_index(CITY, obs, AT) == (50.0, 3)


def test_missing_member_is_corrected_by_offsets():
    obs = [_obs("KAAA", 11.0), _obs("KBBB", 10.0)]
    assert kw.proxy_index(CITY, obs, AT) == (50.0, 2)


def test_latest_reading_at_or_before_settlement_wins():
    obs = [_obs("KAAA", 11.0), _obs("KBBB", 10.0), _obs("KCCC", 9.0),
           _obs("KBBB", 20.0, minutes_before=30), _obs("KBBB", 30.0, minutes_before=-1)]
    assert kw.proxy_index(CITY, obs, AT) == (50.0, 3)


def test_stale_readings_do_not_count_toward_quorum():
    obs = [_obs("KAAA", 11.0), _obs("KBBB", 10.0, minutes_before=76)]
    assert kw.proxy_index(CITY, obs, AT) is None
