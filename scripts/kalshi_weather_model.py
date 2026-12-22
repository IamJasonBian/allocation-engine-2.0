"""Basic in-sample model for Kalshi hourly temperature markets.

For each city, one linear fit of the hourly change in the Kalshi Weather Index:

    settled(T) - proxy(T-1h) = a + b * (hrrr(T) - hrrr(T-1h)) + c * (hrrr(T-1h) - proxy(T-1h))

`proxy` is the METAR proxy index from kalshi_weather.py and `hrrr` is the HRRR
temperature averaged over the city's stations. The residual standard deviation
is the model's sigma, and P(index > strike) comes from a normal around the fit.

Everything is in sample: the fit and the scores use the same hours. The HRRR
history is Open-Meteo's stitched record, which is fresher than the run that was
available an hour before settlement, so the scores flatter the model.

Usage:
    python scripts/kalshi_weather_model.py            # fit, in-sample scores, live edges
    python scripts/kalshi_weather_model.py --days 10
"""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import kalshi_weather as kw

HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Hour:
    """One settled hour: what was known an hour before, and what happened."""

    settle_time: datetime
    settled: float
    proxy_prev: float
    hrrr_prev: float
    hrrr_now: float
    rungs: tuple[tuple[float, bool], ...]  # (strike, settled above it)

    @property
    def features(self) -> tuple[float, float, float]:
        return 1.0, self.hrrr_now - self.hrrr_prev, self.hrrr_prev - self.proxy_prev


@dataclass(frozen=True)
class Fit:
    """Coefficients (a, b, c) and the residual standard deviation, in °F."""

    coef: tuple[float, float, float]
    sigma: float

    def mean(self, proxy_prev: float, hrrr_prev: float, hrrr_now: float) -> float:
        a, b, c = self.coef
        return proxy_prev + a + b * (hrrr_now - hrrr_prev) + c * (hrrr_prev - proxy_prev)


def prob_above(mean: float, sigma: float, strike: float) -> float:
    return 0.5 * math.erfc((strike - mean) / (sigma * math.sqrt(2)))


def _solve(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve a small linear system by Gaussian elimination with partial pivoting."""
    n = len(rhs)
    rows = [row[:] + [value] for row, value in zip(matrix, rhs)]
    for i in range(n):
        pivot = max(range(i, n), key=lambda r: abs(rows[r][i]))
        rows[i], rows[pivot] = rows[pivot], rows[i]
        for r in range(n):
            if r != i:
                factor = rows[r][i] / rows[i][i]
                rows[r] = [x - factor * y for x, y in zip(rows[r], rows[i])]
    return [rows[i][n] / rows[i][i] for i in range(n)]


def fit(hours: list[Hour]) -> Fit:
    """Least-squares fit of the hourly index change on the HRRR change and the HRRR gap."""
    xs = [h.features for h in hours]
    ys = [h.settled - h.proxy_prev for h in hours]
    gram = [[sum(x[i] * x[j] for x in xs) for j in range(3)] for i in range(3)]
    moment = [sum(x[i] * y for x, y in zip(xs, ys)) for i in range(3)]
    coef = _solve(gram, moment)
    residuals = [y - sum(c * v for c, v in zip(coef, x)) for x, y in zip(xs, ys)]
    sigma = math.sqrt(sum(r * r for r in residuals) / (len(residuals) - 3))
    return Fit(tuple(coef), sigma)


def settled_events(series: str, since: datetime) -> list[tuple[datetime, float, tuple]]:
    """Settled hours of one series back to `since`: (settle time, value, rungs)."""
    out, cursor = [], ""
    while True:
        params = dict(series_ticker=series, status="settled", with_nested_markets="true", limit=200)
        if cursor:
            params["cursor"] = cursor
        data = kw._get(f"{kw.KALSHI_API}/events", **params)
        for event in data["events"]:
            when = kw._utc(event["strike_date"])
            value = event["markets"][0]["expiration_value"]
            if when >= since and value:
                rungs = tuple((m["floor_strike"], m["result"] == "yes") for m in event["markets"])
                out.append((when, float(value), rungs))
        cursor = data.get("cursor", "")
        if not cursor or not data["events"] or kw._utc(data["events"][-1]["strike_date"]) < since:
            return out


def hrrr_history(obs: list[kw.Obs], city: kw.City, days: int) -> dict[datetime, float]:
    """HRRR temperature averaged over the member stations for the past `days` and next 6 hours."""
    coords = {o.station: (o.lat, o.lon) for o in obs if o.station in city.offsets_c}
    data = kw._get(kw.HRRR_API,
                   latitude=",".join(str(lat) for lat, _ in coords.values()),
                   longitude=",".join(str(lon) for _, lon in coords.values()),
                   hourly="temperature_2m", models="ncep_hrrr_conus",
                   temperature_unit="fahrenheit", timezone="UTC",
                   past_hours=days * 24, forecast_hours=6)
    points = data if isinstance(data, list) else [data]
    times = [kw._utc(t + "+00:00") for t in points[0]["hourly"]["time"]]
    columns = zip(*(p["hourly"]["temperature_2m"] for p in points))
    return {t: sum(col) / len(col) for t, col in zip(times, columns) if None not in col}


def build(series: str, city: kw.City, days: int) -> tuple[list[Hour], list[kw.Obs], dict]:
    """Join settlements, METAR proxies and HRRR into one row per settled hour."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    # One request per station: the METAR API returns at most 400 rows, about two weeks of one station.
    obs = [o for station in city.offsets_c for o in kw.metars([station], hours=days * 24 + 3)]
    hrrr = hrrr_history(obs, city, days)
    hours = []
    for when, settled, rungs in settled_events(series, since):
        proxy = kw.proxy_index(city, obs, when - HOUR)
        if proxy and when in hrrr and when - HOUR in hrrr:
            hours.append(Hour(when, settled, proxy[0], hrrr[when - HOUR], hrrr[when], rungs))
    return hours, obs, hrrr


def _mae(errors: list[float]) -> float:
    return sum(abs(e) for e in errors) / len(errors)


def _brier(hours: list[Hour], mean_of, sigma: float) -> float:
    scores = [(prob_above(mean_of(h), sigma, strike) - above) ** 2
              for h in hours for strike, above in h.rungs]
    return sum(scores) / len(scores)


def report(name: str, hours: list[Hour], model: Fit) -> None:
    persistence = [h.settled - h.proxy_prev for h in hours]
    raw_hrrr = [h.settled - h.hrrr_now for h in hours]
    fitted = [h.settled - model.mean(h.proxy_prev, h.hrrr_prev, h.hrrr_now) for h in hours]
    persistence_sigma = math.sqrt(sum(e * e for e in persistence) / len(persistence))
    within = sum(abs(e) <= model.sigma for e in fitted) / len(fitted)
    a, b, c = model.coef
    print(f"\n{name}: {len(hours)} hours, {hours[-1].settle_time:%m-%d} to {hours[0].settle_time:%m-%d}")
    print(f"  fit: change = {a:+.2f} {b:+.2f} x HRRR change {c:+.2f} x HRRR gap,  sigma {model.sigma:.2f}°F")
    print(f"  MAE °F     last value {_mae(persistence):.2f}   raw HRRR {_mae(raw_hrrr):.2f}"
          f"   model {_mae(fitted):.2f}")
    print(f"  Brier      last value {_brier(hours, lambda h: h.proxy_prev, persistence_sigma):.4f}"
          f"   model {_brier(hours, lambda h: model.mean(h.proxy_prev, h.hrrr_prev, h.hrrr_now), model.sigma):.4f}")
    print(f"  residuals within 1 sigma: {within:.0%} (a normal gives 68%)")


def live(series: str, city: kw.City, model: Fit, obs: list[kw.Obs], hrrr: dict) -> None:
    now = datetime.now(timezone.utc)
    for ladder in kw.live_ladders(series):
        start = ladder.settle_time - HOUR
        proxy = kw.proxy_index(city, obs, min(now, start))
        if not proxy or ladder.settle_time not in hrrr or start not in hrrr:
            print(f"  {ladder.event_ticker}: missing inputs")
            continue
        mean = model.mean(proxy[0], hrrr[start], hrrr[ladder.settle_time])
        minutes = (ladder.settle_time - now).total_seconds() / 60
        print(f"  {ladder.event_ticker}  settles in {minutes:.0f} min"
              f"   model {mean:.2f} ± {model.sigma:.2f}°F   last proxy {proxy[0]:.2f}")
        for r in ladder.rungs:
            p = prob_above(mean, model.sigma, r.strike)
            edge = max(p - r.yes_ask, r.yes_bid - p)
            if 0.02 < p < 0.98 or 0.02 < r.yes_ask < 0.98:
                print(f"    >{r.strike:6.2f}  model {p:.2f}   bid {r.yes_bid:.2f}  ask {r.yes_ask:.2f}"
                      f"   edge {edge:+.2f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=14, help="history to fit on; the METAR API holds about 14")
    args = parser.parse_args()
    for series, city in kw.CITIES.items():
        hours, obs, hrrr = build(series, city, args.days)
        if len(hours) < 10:
            print(f"\n{city.name}: only {len(hours)} usable hours, skipped")
            continue
        model = fit(hours)
        report(city.name, hours, model)
        live(series, city, model, obs, hrrr)
