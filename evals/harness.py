"""Eval harness for the open-signals intake chain and the individual risk-event pipeline.

A *case* is a labeled scenario function ``fn(env) -> list[Check]``. The harness
gives every case fresh state (signal memory cleared, alerts captured, fake
clock reset, observers rebuilt), runs it, and scores every check. Cases are
expected-value statements of the documented behavior in ``app/signals.py``,
``app/api/signals.py`` and ``app/risk/*`` — where the code's observable
behavior is a deliberate quirk (e.g. a duplicate returns the original result,
including its ``handlers`` list), the case name says so.

Nothing here touches the network, a broker, Redis or Telegram: ``notify`` is
captured in-process and the dedupe/cooldown clock is virtual.
"""

from __future__ import annotations

import logging
import time as _time_module
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from statistics import mean, quantiles

import app.signals as signals_mod
from app.risk import alert_observer as alert_mod

TOKEN = "t0ken"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE_INSTANT = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)


def norm(value):
    """JSON-friendly normal form for expected/actual comparison and reports."""
    if isinstance(value, Enum):
        return norm(value.value)
    if isinstance(value, (set, frozenset)):
        return sorted(norm(v) for v in value)
    if isinstance(value, dict):
        return {str(k): norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [norm(v) for v in value]
    if isinstance(value, float):
        return round(value, 6)
    return value


@dataclass
class Check:
    name: str
    expected: object
    actual: object

    @property
    def passed(self) -> bool:
        return norm(self.expected) == norm(self.actual)

    def to_dict(self) -> dict:
        return {"check": self.name, "expected": norm(self.expected),
                "actual": norm(self.actual), "passed": self.passed}


def ck(name, expected, actual) -> Check:
    return Check(name, expected, actual)


class FakeClock:
    """Virtual epoch for SignalMemory (dedupe TTL / cooldown windows)."""

    def __init__(self, start: float):
        self.now = start

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingObserver:
    """RiskObserver double: records events/price ticks, optionally raises."""

    def __init__(self, raise_on_event=False, raise_on_update=False):
        self.events = []
        self.updates = []
        self.raise_on_event = raise_on_event
        self.raise_on_update = raise_on_update

    def update(self, symbol, price) -> None:
        self.updates.append((symbol, price))  # record the attempt, then fail
        if self.raise_on_update:
            raise RuntimeError("boom-update")

    def on_risk_event(self, event) -> None:
        self.events.append(event)
        if self.raise_on_event:
            raise RuntimeError("boom-event")


class Env:
    """Fresh per-case world: patched notify, fake clock, client factory."""

    def __init__(self):
        self.alerts: list[str] = []
        self.risk_alerts: list[tuple[str, dict]] = []
        self.clock = FakeClock(_time_module.time())
        self.memory = signals_mod.SignalMemory()
        self._orig = {}

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self):
        sig_time = signals_mod.time
        self._orig = {
            "time_fn": sig_time.time,
            "notify": signals_mod.notify,
            "risk_notify": alert_mod._notify,
        }
        sig_time.time = self.clock.time
        signals_mod.notify = lambda msg, **kw: self.alerts.append(msg)
        alert_mod._notify = lambda text, **kw: self.risk_alerts.append((text, kw))
        signals_mod.MEMORY.clear()
        return self

    def __exit__(self, *exc):
        signals_mod.time.time = self._orig["time_fn"]
        signals_mod.notify = self._orig["notify"]
        alert_mod._notify = self._orig["risk_notify"]
        signals_mod.MEMORY.clear()
        return False

    # -- signal intake (Flask) ---------------------------------------------
    def client(self, **cfg):
        from flask import Flask

        from app.api import register_blueprints

        app = Flask(__name__)
        register_blueprints(app)
        config = {"DASHBOARD_REQUEST_TOKEN": TOKEN}
        config.update(cfg)
        app.config.update(config)
        return app.test_client()

    @staticmethod
    def body(**over):
        body = {"signal_id": str(uuid.uuid4()), "symbol": "mu", "quantity": 2,
                "source": "ext-bot", "reason": "rsi>80"}
        body.update(over)
        return body

    def post(self, client, side="sell", headers=None, **over):
        return client.post(f"/api/signals/{side}", json=self.body(**over),
                           headers=headers or {})

    # -- signal chain (direct) ----------------------------------------------
    @staticmethod
    def make_signal(**over):
        params = dict(signal_id=str(uuid.uuid4()), side="SELL", symbol="MU",
                      quantity=2.0, source="ext-bot", reason="rsi>80",
                      received_at=BASE_INSTANT,
                      expires_at=BASE_INSTANT + timedelta(seconds=300))
        params.update(over)
        return signals_mod.Signal(**params)

    def chain(self, listeners=("alert",), ttl=86400, cooldown=300):
        return signals_mod.build_chain(list(listeners), self.memory,
                                       dedupe_ttl=ttl, cooldown=cooldown)

    def run_signal(self, signal, chain=None):
        return signals_mod.run_chain(signal, chain or self.chain(), self.memory)


@dataclass
class Case:
    name: str
    section: str
    tags: tuple[str, ...]
    fn: object  # Callable[[Env], list[Check]]


@dataclass
class CaseResult:
    name: str
    section: str
    tags: tuple[str, ...]
    checks: list[Check] = field(default_factory=list)
    latency_ms: float = 0.0
    error: str | None = None

    @property
    def passed(self) -> int:
        return sum(c.passed for c in self.checks)

    def to_dict(self) -> dict:
        return {"case": self.name, "section": self.section, "tags": list(self.tags),
                "checks": [c.to_dict() for c in self.checks],
                "passed": self.passed, "total": len(self.checks),
                "latency_ms": round(self.latency_ms, 3), "error": self.error}


def run_case(case: Case) -> CaseResult:
    result = CaseResult(case.name, case.section, case.tags)
    start = _time_module.perf_counter()
    logging.disable(logging.CRITICAL)  # expected app logs (500s, isolation) are outcomes, not noise
    try:
        with Env() as env:
            result.checks = list(case.fn(env))
    except Exception:
        result.error = traceback.format_exc(limit=3)
        result.checks.append(Check("case_completed", "no exception", result.error))
    finally:
        logging.disable(logging.NOTSET)
    result.latency_ms = (_time_module.perf_counter() - start) * 1000
    return result


def _aggregate(results):
    agg = {}
    for r in results:
        for key in (r.section, *r.tags):
            bucket = agg.setdefault(key, {"checks": 0, "passed": 0})
            bucket["checks"] += len(r.checks)
            bucket["passed"] += r.passed
    for bucket in agg.values():
        bucket["accuracy"] = round(bucket["passed"] / bucket["checks"], 4) if bucket["checks"] else None
    return agg


def run_all(cases, sections=None, tags=None) -> dict:
    selected = [c for c in cases
                if (not sections or c.section in sections)
                and (not tags or set(tags) & set(c.tags))]
    results = [run_case(c) for c in selected]
    checks = sum(len(r.checks) for r in results)
    passed = sum(r.passed for r in results)
    lat = sorted(r.latency_ms for r in results)
    latency = {"count": len(lat)}
    if lat:
        latency.update(mean_ms=round(mean(lat), 3), max_ms=round(lat[-1], 3),
                       p95_ms=round(quantiles(lat, n=20)[-1], 3) if len(lat) >= 20 else round(lat[-1], 3))
    failures = [{"case": r.name, "section": r.section, **c.to_dict()}
                for r in results for c in r.checks if not c.passed]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "totals": {"cases": len(results), "checks": checks, "passed": passed,
                   "failed": checks - passed,
                   "accuracy": round(passed / checks, 4) if checks else None},
        "by_section_or_tag": _aggregate(results),
        "latency_ms": latency,
        "slowest_cases": [{"case": r.name, "latency_ms": round(r.latency_ms, 3)}
                          for r in sorted(results, key=lambda r: -r.latency_ms)[:5]],
        "failures": failures,
        "cases": [r.to_dict() for r in results],
    }


def render(report: dict) -> str:
    totals = report["totals"]
    lines = [
        f"cases={totals['cases']} checks={totals['checks']} "
        f"passed={totals['passed']} failed={totals['failed']} accuracy={totals['accuracy']}",
        f"latency_ms mean={report['latency_ms'].get('mean_ms')} "
        f"p95={report['latency_ms'].get('p95_ms')} max={report['latency_ms'].get('max_ms')}",
        "",
    ]
    for key in sorted(report["by_section_or_tag"]):
        b = report["by_section_or_tag"][key]
        lines.append(f"  {key:<28} {b['passed']:>3}/{b['checks']:<3} acc={b['accuracy']}")
    if report["slowest_cases"]:
        lines += ["", "slowest:"]
        lines += [f"  {s['latency_ms']:>8}ms  {s['case']}" for s in report["slowest_cases"]]
    if report["failures"]:
        lines += ["", "failures:"]
        for f in report["failures"]:
            lines.append(f"  [{f['section']}] {f['case']} :: {f['check']}")
            lines.append(f"    expected={f['expected']!r}")
            lines.append(f"    actual  ={f['actual']!r}")
    return "\n".join(lines)
