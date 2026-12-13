# Signal-chain & risk-event evals

Offline eval harness for the two backend chains on the `feat/signal-handler-chain`
branch:

1. **Open signals intake** — `POST /api/signals/{buy,sell}` (`app/api/signals.py`)
   into the handler chain (`app/signals.py`):
   `dedupe → freshness → cooldown → <SIGNAL_HANDLERS listeners>`
2. **Individual risk events** — producers (`app/risk/option_loss.py`,
   `app/risk/mental_stops.py`, `app/shadow_index.py`) emitting one `RiskEvent`
   per breach, dispatched by `RiskSubject` (`app/risk/observer.py`) to
   `AlertObserver` / `RebalancerObserver`.

## Run

```bash
python3 -m evals.run_evals                       # full scorecard, exit 1 on any failure
python3 -m evals.run_evals --section chain       # one section (repeatable)
python3 -m evals.run_evals --tag cooldown        # one tag/axis (repeatable)
python3 -m evals.run_evals --json report.json    # machine-readable report
python3 -m pytest tests/test_signal_risk_evals.py -q   # CI gate (same suite)
```

Current suite: **38 cases / 153 checks**, all passing. Sections: `intake`,
`chain`, `risk-producers`, `risk-dispatch`, `risk-observers`, `e2e`.
Tags roll the same checks up by axis (`dedupe`, `freshness`, `cooldown`,
`thresholds`, `boundaries`, `routing`, `severity`, `rearm`, `rebalance`,
`validation`, `auth`, `formatting`, `isolation`, `sequences`, `quirk`).

## How a case works

Each case (`evals/cases.py`) is a labeled scenario returning explicit
`(expected, actual)` checks. The harness (`evals/harness.py`) gives every case
fresh state: signal memory cleared, `notify` captured in-process, a virtual
clock for dedupe/cooldown windows, and rebuilt observers. No network, broker,
Redis or Telegram is touched, and app logs are suppressed (expected 500s and
observer-isolation failures are outcomes, reported as failed checks, not log
noise).

Expected values encode the *documented* behavior in the module docstrings.
Deliberate observable quirks are pinned by `quirk`-tagged checks so a future
behavior change is a conscious edit, not a silent drift:

- a duplicate `signal_id` returns the **original result verbatim** (including
  its `handlers` list) plus `duplicate: true`, and does not re-enter cooldown;
- a **suppressed** signal is remembered too — resending it yields a duplicate
  of the suppressed result and does not increment the cooldown count;
- an expired signal still alerts (`EXPIRED, notify only`) but never cools;
- auth on the intake is **reported, not enforced** (notify-only today);
- `SIGNAL_HANDLERS=""` runs the guards only; an unknown listener is a 500 and
  the signal is *not* remembered (retry can succeed);
- `RiskSubject.notify_observers()` replays the last event to everyone
  currently attached (late observers get it once, existing ones again);
- price broadcasts (`set_price`) reach every observer regardless of event filter.

## Latency numbers

The runner times each case in-process (`latency_ms` mean/p95/max + slowest
cases). Intake cases build a fresh Flask app + test client per case, so their
~10–20ms is mostly app setup, not chain work — use `--section chain` (or
`risk-*`) for pure chain/dispatch cost. These are relative backend-cost
measures on this machine, not HTTP throughput benchmarks.

## Benchmarking events (`benchmark_events.py`)

```bash
python3 -m evals.benchmark_events              # full workloads (~6s here)
python3 -m evals.benchmark_events --quick      # smoke sizes (also a pytest gate)
python3 -m evals.benchmark_events --json bench.json
```

In-process only — notifications are captured, never sent, and no live URL is
hit (the intake alert listener posts to Telegram in production). Each scenario
reports ops/sec plus mean/p50/p95/p99 per-op latency. Snapshot from the full
run on this machine (Python 3.14, 2026-12-13; treat as relative, not absolute):

| scenario | ops/s | mean µs | p95 µs |
|---|---:|---:|---:|
| chain fresh alert (unique id+symbol, n=5000) | 6,291 | 159 | 288 |
| chain duplicate lookup (10,001 seen ids) | 1,634 | 612 | 657 |
| chain cooldown suppressed | 6,434 | 155 | 286 |
| API intake POST (test client, n=2000) | 9,377 | 107 | 118 |
| risk drawdowns, book of 1,000 | 1,330 | 752 | 785 |
| risk mental stops, book of 1,000 | 513 | 1,950 | 2,097 |
| risk dispatch notify (3 observers) | 370,494 | 2.6 | 3.1 |
| shadow order drift, 100 orders | 4,602 | 217 | 232 |

The scaling finding: `SignalMemory.lookup()` rebuilds the dedupe table
(evicting expired entries) on **every** call, so chain cost grows with the
number of seen signal ids — a lookup miss costs ~63µs at 1,001 seen ids vs
~612µs at 10,001. The fresh-alert loop shows the same effect internally
(its per-op cost climbs as its own table grows to 5,000).

## Adding a case

Append a function in `evals/cases.py` returning `ck(name, expected, actual)`
checks (snapshot any `len(env.alerts)`-style value *at the point in the
sequence it describes* — later steps mutate it), then register a `Case` with a
section and tags. Keep expected values derived from the module docstrings, not
copied from observed output, so the eval can disagree with the code.
