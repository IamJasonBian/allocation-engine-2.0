"""Benchmark the signal chain and the individual risk-event pipeline.

In-process only: notifications are captured, never sent, and no live URL is
hit (the intake's alert listener would post to Telegram in production).
Each scenario reports ops/sec and per-op latency percentiles, which makes
scaling costs visible — e.g. SignalMemory.lookup() rescans the whole dedupe
table on every call, so duplicate/fresh lookups degrade as seen-ids grow.

    python3 -m evals.benchmark_events [--quick] [--json PATH]
"""

import argparse
import json
import logging
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import app.signals as signals_mod
from app.enums import RiskEventType
from app.risk import alert_observer as alert_mod
from app.risk.events import RiskEvent
from app.risk.mental_stops import check_mental_stops
from app.risk.observer import RiskSubject
from app.risk.option_loss import check_option_drawdowns
from app.risk.rebalancer_observer import RebalancerObserver
from app.shadow_index import IndexConfig, check_order_shadow_drift

BASE = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)
CFG = IndexConfig(shadow_symbol="BTC.shadow", etf_symbol="BTC",
                  crypto_symbol="BTC/USD", last_close=31.05, btc_at_close=70_000)


def _pct(samples, q):
    if not samples:
        return 0.0
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] / 1000.0  # us


def _result(name, n, samples_ns, total_ns):
    return {
        "scenario": name,
        "ops": n,
        "ops_per_sec": round(n / (total_ns / 1e9), 1) if total_ns else 0.0,
        "mean_us": round(sum(samples_ns) / len(samples_ns) / 1000.0, 2) if samples_ns else 0.0,
        "p50_us": round(_pct(samples_ns, 0.50), 2),
        "p95_us": round(_pct(samples_ns, 0.95), 2),
        "p99_us": round(_pct(samples_ns, 0.99), 2),
        "max_us": round(max(samples_ns) / 1000.0, 2) if samples_ns else 0.0,
        "total_ms": round(total_ns / 1e6, 1),
    }


def _time_loop(name, n, fn):
    samples = []
    start = time.perf_counter_ns()
    for i in range(n):
        t0 = time.perf_counter_ns()
        fn(i)
        samples.append(time.perf_counter_ns() - t0)
    return _result(name, n, samples, time.perf_counter_ns() - start)


def _signal(i, symbol=None, side="SELL", gid=None):
    return signals_mod.Signal(
        signal_id=gid or str(uuid.uuid4()), side=side,
        symbol=symbol or f"SYM{i}", quantity=1.0, source="bench",
        reason="bench", received_at=BASE,
        expires_at=BASE + timedelta(seconds=300))


def bench_chain_fresh(n):
    mem = signals_mod.SignalMemory()
    chain = signals_mod.build_chain(["alert"], mem, dedupe_ttl=86400, cooldown=300)
    return _time_loop("chain_fresh_alert (unique id+symbol)", n,
                      lambda i: signals_mod.run_chain(_signal(i), chain, mem))


def bench_chain_duplicate(n, seen=10_000):
    mem = signals_mod.SignalMemory()
    chain = signals_mod.build_chain(["alert"], mem, dedupe_ttl=86400, cooldown=300)
    warm = _signal(0, gid=str(uuid.uuid4()))
    signals_mod.run_chain(warm, chain, mem)
    for i in range(seen):
        mem.remember(f"fill-{i}", {"signal_id": f"fill-{i}", "status": "alerted"})
    dup = _time_loop(f"chain_duplicate_lookup (seen={seen + 1})", n,
                     lambda i: signals_mod.run_chain(_signal(i, gid=warm.signal_id), chain, mem))
    fresh = _time_loop(f"chain_fresh_lookup (seen={seen + 1})", max(100, n // 10),
                       lambda i: mem.lookup(f"never-{i}", 86400))
    dup["note_seen_ids"] = seen + 1
    fresh["scenario"] = f"memory_lookup_miss (seen={seen + 1})"
    return [dup, fresh]


def bench_chain_suppressed(n):
    mem = signals_mod.SignalMemory()
    chain = signals_mod.build_chain(["alert"], mem, dedupe_ttl=86400, cooldown=300)
    signals_mod.run_chain(_signal(0, symbol="MU"), chain, mem)
    return _time_loop("chain_cooldown_suppressed", n,
                      lambda i: signals_mod.run_chain(_signal(i, symbol="MU"), chain, mem))


def bench_api_intake(n):
    from flask import Flask

    from app.api import register_blueprints

    signals_mod.MEMORY.clear()
    app = Flask(__name__)
    register_blueprints(app)
    app.config.update(DASHBOARD_REQUEST_TOKEN="bench")
    client = app.test_client()

    def post(i):
        client.post("/api/signals/sell", json={
            "signal_id": str(uuid.uuid4()), "symbol": f"SYM{i}", "quantity": 1,
            "source": "bench", "reason": "bench"})

    for i in range(5):  # warmup: app setup, first-request paths
        post(10_000 + i)
    signals_mod.MEMORY.clear()
    return _time_loop("api_intake_post_test_client", n, post)


def _book(n, breach_every=3):
    book = []
    for i in range(n):
        mark = 1.0 if i % breach_every == 0 else 1.9  # -50% breach vs -5%
        book.append({"chain_symbol": f"S{i % 50}", "option_type": "call",
                     "position_type": "long", "strike": 100.0 + i,
                     "expiration": "2026-11-20", "quantity": 1.0,
                     "purchase_price": 2.0, "mark_price": mark})
    return book


def bench_risk_producers(sizes):
    out = []
    for size in sizes:
        book = _book(size)
        out.append(_time_loop(f"risk_check_option_drawdowns_book{size}", 200,
                              lambda i, b=book: check_option_drawdowns(b)))
        out.append(_time_loop(f"risk_check_mental_stops_book{size}", 200,
                              lambda i, b=book: check_mental_stops(b, {}, date(2026, 11, 5))))
    return out


def bench_risk_dispatch(n):
    subj = RiskSubject()
    subj.attach(alert_mod.AlertObserver())
    subj.attach(RebalancerObserver())
    subj.attach(alert_mod.AlertObserver(), RiskEventType.OPTION_DRAWDOWN)
    events = [
        RiskEvent(RiskEventType.PRICE_DEPEG, "BTC", 0.11, "depeg",
                  metadata={"asset_type": "shadow_equity", "order_id": "o1",
                            "side": "BUY", "limit_price": 31.0,
                            "projected_price": 34.0, "quantity": 1}),
        RiskEvent(RiskEventType.OPTION_DRAWDOWN, "SPY CALL 1 2026-10-17", 0.3, "dd",
                  metadata={"purchase_price": 2.0, "mark_price": 1.4, "quantity": 1}),
    ]
    return _time_loop("risk_dispatch_notify (3 observers)", n,
                      lambda i: subj.notify(events[i % 2]))


def bench_shadow_orders(n_orders=100, reps=200):
    orders = [{"id": f"o{i}", "symbol": "BTC", "side": "BUY",
               "limit_price": 31.0, "qty": 1} for i in range(n_orders)]
    return _time_loop(f"risk_check_order_shadow_drift_orders{n_orders}", reps,
                      lambda i: check_order_shadow_drift(78_000, CFG, orders))


def run_benchmarks(quick=False):
    counts = {"fresh": 500 if quick else 5000,
              "dup": 500 if quick else 5000,
              "suppressed": 500 if quick else 5000,
              "api": 200 if quick else 2000,
              "dispatch": 1000 if quick else 20000}
    sizes = [10, 100] if quick else [10, 100, 1000]
    orig_notify, orig_risk_notify = signals_mod.notify, alert_mod._notify
    signals_mod.notify = lambda msg, **kw: None
    alert_mod._notify = lambda text, **kw: None
    logging.disable(logging.CRITICAL)  # producers log per breach; that is not the measurement
    try:
        results = [
            bench_chain_fresh(counts["fresh"]),
            *bench_chain_duplicate(counts["dup"], seen=1000 if quick else 10_000),
            bench_chain_suppressed(counts["suppressed"]),
            bench_api_intake(counts["api"]),
            *bench_risk_producers(sizes),
            bench_risk_dispatch(counts["dispatch"]),
            bench_shadow_orders(reps=50 if quick else 200),
        ]
    finally:
        logging.disable(logging.NOTSET)
        signals_mod.notify = orig_notify
        alert_mod._notify = orig_risk_notify
        signals_mod.MEMORY.clear()
    return results


def render(results):
    lines = [f"{'scenario':<48} {'ops/s':>12} {'meanµs':>9} {'p50µs':>9} {'p95µs':>10} {'p99µs':>10}"]
    for r in results:
        lines.append(f"{r['scenario']:<48} {r['ops_per_sec']:>12,.1f} {r['mean_us']:>9.2f} "
                     f"{r['p50_us']:>9.2f} {r['p95_us']:>10.2f} {r['p99_us']:>10.2f}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="smaller workloads")
    parser.add_argument("--json", type=str, help="write results JSON to this path")
    args = parser.parse_args(argv)
    results = run_benchmarks(quick=args.quick)
    print(render(results))
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(results, fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
