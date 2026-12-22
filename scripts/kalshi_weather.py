"""Read-only connectors for Kalshi hourly temperature markets.

Kalshi side: live strike ladders and settled index values (public API, no key).
Weather side: METAR observations, a METAR-based proxy of the Kalshi Weather Index,
and the HRRR forecast (via Open-Meteo) for the same stations.

Usage:
    python scripts/kalshi_weather.py snapshot          # live ladders + proxy index + HRRR
    python scripts/kalshi_weather.py check [-n 12]     # proxy index vs Kalshi settled values
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
METAR_API = "https://aviationweather.gov/api/data/metar"
HRRR_API = "https://api.open-meteo.com/v1/forecast"
FALLBACK_MAX_AGE = timedelta(minutes=75)


@dataclass(frozen=True)
class City:
    """One Kalshi Weather Index configuration, from the series' contract terms PDF.

    Offsets are the launch values. Kalshi re-estimates them weekly, and they only
    change the index when a member station is missing.
    """

    name: str
    offsets_c: dict[str, float]
    quorum: int


CITIES = {
    "KXTEMPNYCHS": City("New York City", {
        "KLGA": 1.0, "KEWR": 1.0, "KTEB": 1.0, "KCDW": 0.0,
        "KHPN": -1.0, "KFRG": 0.0, "KSMQ": -1.0, "KISP": 0.0}, 7),
    "KXTEMPCHIHS": City("Chicago Metro", {
        "KMDW": 1.0, "KORD": 0.5, "KPWK": 0.0, "KDPA": -0.5, "KARR": -1.0}, 4),
    "KXTEMPLAXHS": City("Coastal Los Angeles", {
        "KHHR": 0.0, "KLAX": -1.0, "KSMO": -1.0, "KLGB": 0.5, "KSNA": 1.0}, 4),
    "KXTEMPMIAH": City("Miami", {
        "KMIA": 0.0, "KOPF": -0.5, "KFLL": 0.0, "KFXE": 0.0, "KPMP": 0.0}, 4),
}


@dataclass(frozen=True)
class Rung:
    """One 'index above strike' market in an hourly event."""

    ticker: str
    strike: float
    yes_bid: float
    yes_ask: float
    bid_size: float
    ask_size: float


@dataclass(frozen=True)
class Ladder:
    """All rungs of one hourly event, sorted by strike."""

    event_ticker: str
    settle_time: datetime
    rungs: list[Rung]


@dataclass(frozen=True)
class Obs:
    """One METAR/SPECI air temperature reading."""

    station: str
    time: datetime
    temp_c: float
    lat: float
    lon: float


def _get(url: str, **params) -> dict | list:
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "kalshi-weather-connectors"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _c_to_f(c: float) -> float:
    return c * 9 / 5 + 32


def live_ladders(series: str) -> list[Ladder]:
    """Fetch the open hourly events of one series with their order-book tops.

    Args:
        series: Kalshi series ticker, e.g. 'KXTEMPNYCHS'.

    Returns:
        One Ladder per open event, soonest settlement first.
    """
    data = _get(f"{KALSHI_API}/events", series_ticker=series, status="open",
                with_nested_markets="true", limit=50)
    ladders = []
    for event in data["events"]:
        rungs = sorted(
            (Rung(m["ticker"], m["floor_strike"],
                  float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"]),
                  float(m["yes_bid_size_fp"]), float(m["yes_ask_size_fp"]))
             for m in event["markets"]),
            key=lambda r: r.strike)
        ladders.append(Ladder(event["event_ticker"], _utc(event["strike_date"]), rungs))
    return sorted(ladders, key=lambda l: l.settle_time)


def settlements(series: str, limit: int = 12) -> list[tuple[datetime, float]]:
    """Fetch the most recent settled index values of one series.

    Returns:
        (settlement time, index value in °F) pairs, newest first.
    """
    data = _get(f"{KALSHI_API}/events", series_ticker=series, status="settled",
                with_nested_markets="true", limit=limit)
    out = []
    for event in data["events"]:
        value = event["markets"][0]["expiration_value"]
        if value:
            out.append((_utc(event["strike_date"]), float(value)))
    return sorted(out, reverse=True)


def metars(stations: list[str], hours: int = 2) -> list[Obs]:
    """Fetch recent METAR/SPECI temperatures, using the 0.1°C T-group when present."""
    rows = _get(METAR_API, ids=",".join(stations), format="json", hours=hours)
    out = []
    for row in rows:
        temp = row.get("temp")
        tgroup = re.search(r"\sT([01])(\d{3})[01]\d{3}", row.get("rawOb", ""))
        if tgroup:
            temp = int(tgroup.group(2)) / 10 * (-1 if tgroup.group(1) == "1" else 1)
        if temp is None:
            continue
        out.append(Obs(row["icaoId"], datetime.fromtimestamp(row["obsTime"], timezone.utc),
                       float(temp), row["lat"], row["lon"]))
    return out


def proxy_index(city: City, obs: list[Obs], at: datetime) -> tuple[float, int] | None:
    """Approximate the Kalshi Weather Index from METARs.

    The real index uses 1-minute ASOS data from Synoptic. This applies the same
    formula to each member's latest METAR at or before `at`, within 75 minutes.

    Returns:
        (index in °F, member count), or None when the quorum is not met.
    """
    latest: dict[str, Obs] = {}
    for o in obs:
        if o.station in city.offsets_c and at - FALLBACK_MAX_AGE <= o.time <= at:
            if o.station not in latest or o.time > latest[o.station].time:
                latest[o.station] = o
    if len(latest) < city.quorum:
        return None
    reference = sum(city.offsets_c.values()) / len(city.offsets_c)
    adjusted = [o.temp_c - city.offsets_c[o.station] + reference for o in latest.values()]
    return round(_c_to_f(sum(adjusted) / len(adjusted)), 2), len(latest)


def hrrr_index(obs: list[Obs], city: City) -> dict[datetime, float]:
    """HRRR 2 m temperature averaged over the member stations, by valid hour (UTC).

    Returns:
        {valid time: mean °F} for the last hour and the next six.
    """
    coords = {o.station: (o.lat, o.lon) for o in obs if o.station in city.offsets_c}
    data = _get(HRRR_API,
                latitude=",".join(str(lat) for lat, _ in coords.values()),
                longitude=",".join(str(lon) for _, lon in coords.values()),
                hourly="temperature_2m", models="ncep_hrrr_conus",
                temperature_unit="fahrenheit", timezone="UTC",
                past_hours=1, forecast_hours=6)
    points = data if isinstance(data, list) else [data]
    times = [_utc(t + "+00:00") for t in points[0]["hourly"]["time"]]
    columns = zip(*(p["hourly"]["temperature_2m"] for p in points))
    return {t: round(sum(col) / len(col), 2) for t, col in zip(times, columns)}


def snapshot() -> None:
    now = datetime.now(timezone.utc)
    for series, city in CITIES.items():
        obs = metars(list(city.offsets_c))
        proxy = proxy_index(city, obs, now)
        hrrr = hrrr_index(obs, city)
        print(f"\n{city.name} ({series})  proxy index now: "
              + (f"{proxy[0]}°F from {proxy[1]} stations" if proxy else "no quorum"))
        ladders = live_ladders(series)
        if not ladders:
            print("  no open events")
        for ladder in ladders:
            forecast = hrrr.get(ladder.settle_time)
            print(f"  {ladder.event_ticker}  settles {ladder.settle_time:%H:%MZ}"
                  f"  HRRR {forecast}°F")
            for r in ladder.rungs:
                print(f"    >{r.strike:6.2f}  bid {r.yes_bid:.2f} x {r.bid_size:8.0f}"
                      f"   ask {r.yes_ask:.2f} x {r.ask_size:8.0f}")


def check(n: int) -> None:
    for series, city in CITIES.items():
        settled = settlements(series, n)
        if not settled:
            print(f"\n{city.name}: no settled events")
            continue
        hours = int((datetime.now(timezone.utc) - settled[-1][0]).total_seconds() // 3600) + 3
        obs = metars(list(city.offsets_c), hours)
        print(f"\n{city.name} ({series})   settle time    kalshi   proxy   diff")
        errors = []
        for when, value in settled:
            proxy = proxy_index(city, obs, when)
            if proxy is None:
                print(f"  {when:%m-%d %H:%MZ}  {value:6.2f}   no quorum")
                continue
            errors.append(abs(proxy[0] - value))
            print(f"  {when:%m-%d %H:%MZ}  {value:6.2f}  {proxy[0]:6.2f}  {proxy[0] - value:+.2f}")
        if errors:
            print(f"  mean abs diff {sum(errors) / len(errors):.2f}°F over {len(errors)} hours")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    sub.add_parser("check").add_argument("-n", type=int, default=12)
    args = parser.parse_args()
    snapshot() if args.cmd == "snapshot" else check(args.n)
