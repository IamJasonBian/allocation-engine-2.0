import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import kalshi_weather_model as model  # noqa: E402

T = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)


def _hour(proxy_prev, hrrr_prev, hrrr_now, noise=0.0):
    settled = proxy_prev + 0.2 + 0.9 * (hrrr_now - hrrr_prev) + 0.3 * (hrrr_prev - proxy_prev) + noise
    return model.Hour(T, settled, proxy_prev, hrrr_prev, hrrr_now, ())


def test_fit_recovers_the_coefficients_that_made_the_data():
    hours = [_hour(40 + i, 41 + i * 0.7, 42 + (i % 5), noise=0.01 * (-1) ** i) for i in range(30)]
    fitted = model.fit(hours)
    assert [round(c, 1) for c in fitted.coef] == [0.2, 0.9, 0.3]
    assert fitted.sigma < 0.02


def test_mean_applies_the_fit_to_new_inputs():
    fitted = model.Fit((0.2, 0.9, 0.3), 0.5)
    assert round(fitted.mean(proxy_prev=40.0, hrrr_prev=41.0, hrrr_now=43.0), 2) == 42.3


def test_prob_above_is_half_at_the_mean_and_falls_with_the_strike():
    assert model.prob_above(40.0, 0.5, 40.0) == 0.5
    assert model.prob_above(40.0, 0.5, 39.0) > 0.97
    assert model.prob_above(40.0, 0.5, 41.0) < 0.03
