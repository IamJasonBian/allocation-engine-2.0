"""Gate: the signal-chain / risk-event eval suite must stay green.

The callable cases live in evals/cases.py (report-only runner:
``python3 -m evals.run_evals``); this test makes CI fail when documented
chain/dispatch behavior drifts, and pins a minimum check count so cases
cannot silently evaporate.
"""

from evals.cases import CASES
from evals.harness import run_all


def test_signal_risk_evals_pass():
    report = run_all(CASES)
    failures = report["failures"]
    assert report["totals"]["cases"] >= 35, report["totals"]
    assert report["totals"]["checks"] >= 120, report["totals"]
    assert failures == [], "\n" + "\n".join(
        f"{f['case']} :: {f['check']}\n  expected={f['expected']!r}\n  actual={f['actual']!r}"
        for f in failures)
    assert report["latency_ms"]["count"] == report["totals"]["cases"]


def test_event_benchmarks_quick_run():
    from evals.benchmark_events import run_benchmarks

    results = run_benchmarks(quick=True)
    by_name = {r["scenario"]: r for r in results}
    assert len(results) >= 10
    for required in ("chain_fresh_alert (unique id+symbol)",
                     "api_intake_post_test_client",
                     "risk_dispatch_notify (3 observers)"):
        assert required in by_name, sorted(by_name)
    assert all(r["ops"] > 0 and r["ops_per_sec"] > 0 and r["p95_us"] >= r["p50_us"]
               for r in results)
