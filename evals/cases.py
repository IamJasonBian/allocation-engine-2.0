"""Labeled eval cases for the signals chain and the individual risk-event pipeline.

Sections:
  intake           POST /api/signals/{buy,sell} — the open intake surface
  chain            app.signals build_chain/run_chain stage semantics (direct)
  risk-producers   option_loss / mental_stops / shadow_index -> RiskEvent
  risk-dispatch    RiskSubject routing, isolation, replay, severity
  risk-observers   AlertObserver / RebalancerObserver / drawdown alert loop
  e2e              producer -> subject -> observers, API sequences over time
"""

from datetime import date, timedelta, timezone

from app.background import alert_option_drawdowns
from app.enums import AssetType, RiskEventType
from app.risk.alert_observer import AlertObserver
from app.risk.events import RiskEvent
from app.risk.mental_stops import check_mental_stops, group_positions
from app.risk.observer import RiskSubject
from app.risk.option_loss import check_option_drawdowns
from app.risk.rebalancer_observer import RebalancerObserver
from app.shadow_index import IndexConfig, check_order_shadow_drift, check_shadow_drift

from evals.harness import AUTH, BASE_INSTANT, TOKEN, Case, RecordingObserver, ck

D = date(2026, 11, 5)  # inside the mental-stops window (until 2026-11-23)


def opt(sym="SPY", strike=500.0, buy=2.0, mark=1.4, qty=2.0, short=False,
        exp="2026-10-17", kind="call"):
    return {"chain_symbol": sym, "option_type": kind, "strike": strike,
            "expiration": exp, "quantity": qty, "purchase_price": buy,
            "mark_price": mark, "position_type": "short" if short else "long"}


def positions(sym="NBIS", strike=230, buy=2.0, mark=1.0, qty=1.0, short=False):
    return [opt(sym, strike, buy, mark, qty, short, exp="2026-11-20")]


def risk_event(etype=RiskEventType.PRICE_DEPEG, symbol="BTC", drift=0.1,
               message="m", metadata=None, snapshot_key=None):
    return RiskEvent(event_type=etype, symbol=symbol, drift_pct=drift,
                     message=message, metadata=metadata or {},
                     snapshot_key=snapshot_key)


# --------------------------------------------------------------------- intake

def intake_valid_sell(env):
    c = env.client()
    body = env.body()
    r = c.post("/api/signals/sell", json=body)
    out = r.get_json()
    return [
        ck("http_status", 202, r.status_code),
        ck("status", "alerted", out.get("status")),
        ck("handlers_in_order", ["dedupe", "freshness", "cooldown", "alert"], out.get("handlers")),
        ck("authorized_reported_false", False, out.get("authorized")),
        ck("alert_count", 1, len(env.alerts)),
        ck("alert_prefix", True, env.alerts[0].startswith(
            "[sell-signal] SELL 2 MU @ market from ext-bot [UNAUTHORIZED]")),
        ck("alert_carries_guid", True, f"id={body['signal_id']}" in env.alerts[0]),
        ck("result_echoes_guid", body["signal_id"], out.get("signal_id")),
    ]


def intake_valid_buy_authorized(env):
    r = env.post(env.client(), side="buy", headers=AUTH,
                 limit_price=950, market_hours="extended_hours")
    out = r.get_json()
    return [
        ck("authorized_true", True, out.get("authorized")),
        ck("alert_has_limit_and_hours", True, "BUY 2 MU @ 950.0 (extended_hours)" in env.alerts[0]),
        ck("alert_marked_authorized", True, "[authorized]" in env.alerts[0]),
    ]


def intake_auth_reported_not_enforced(env):
    wrong = env.post(env.client(), side="sell", headers={"Authorization": "Bearer nope"})
    no_token_client = env.client(DASHBOARD_REQUEST_TOKEN="")
    no_cfg = env.post(no_token_client, side="sell", headers=AUTH, symbol="NBIS")
    return [
        ck("wrong_token_still_202_alerted", ("alerted", False),
           (wrong.get_json().get("status"), wrong.get_json().get("authorized"))),
        ck("empty_configured_token_never_authorizes", False, no_cfg.get_json().get("authorized")),
        ck("both_alerted_notify_only", 2, len(env.alerts)),
    ]


def intake_unknown_side_and_case(env):
    c = env.client()
    bad = c.post("/api/signals/short", json=env.body())
    ok = env.post(c, side="Buy", headers=AUTH)
    return [
        ck("unknown_side_404", 404, bad.status_code),
        ck("side_case_insensitive_202", 202, ok.status_code),
        ck("side_normalized_upper", "BUY", ok.get_json().get("side")),
        ck("only_valid_alerted", 1, len(env.alerts)),
    ]


def intake_guid_rules(env):
    c = env.client()
    checks = []
    for label, bad_id in [("missing", None), ("empty", ""), ("not_guid", "not-a-guid"), ("short", "123")]:
        body = env.body()
        body["signal_id"] = bad_id
        checks.append(ck(f"guid_{label}_400", 400, c.post("/api/signals/sell", json=body).status_code))
    upper = env.body()
    upper["signal_id"] = upper["signal_id"].upper()
    r = c.post("/api/signals/sell", json=upper)
    checks += [
        ck("uppercase_guid_accepted", 202, r.status_code),
        ck("guid_normalized_lowercase", upper["signal_id"].lower(), r.get_json().get("signal_id")),
        ck("bad_guids_never_alert", 1, len(env.alerts)),
    ]
    return checks


def intake_validation_sweep(env):
    c = env.client()
    bads = [{"symbol": "MU2"}, {"symbol": ""}, {"symbol": "M;U"},
            {"quantity": -1}, {"quantity": 0}, {"quantity": "x"}, {"quantity": "inf"},
            {"limit_price": 0}, {"limit_price": -5}, {"limit_price": "x"},
            {"market_hours": "weekend"}, {"expires_at": "soon"}]
    got = [c.post("/api/signals/sell", json=env.body(**b)).status_code for b in bads]
    return [
        ck("all_bad_inputs_400", [400] * len(bads), got),
        ck("bad_inputs_never_alert", 0, len(env.alerts)),
    ]


def intake_coercions(env):
    c = env.client()
    long_sym = env.post(c, symbol="ABCDEFGHIJKLMN")
    numeric_qty = env.post(c, symbol="NBIS", quantity="2.5")
    return [
        ck("symbol_truncated_to_12", "ABCDEFGHIJKL", long_sym.get_json().get("symbol")),
        ck("string_quantity_accepted", "alerted", numeric_qty.get_json().get("status")),
        ck("quantity_formatted", True, "2.5 NBIS" in env.alerts[-1]),
    ]


def intake_expiry_rules(env):
    c = env.client()
    naive_past = (BASE_INSTANT - timedelta(days=365)).replace(tzinfo=None).isoformat()
    past = c.post("/api/signals/sell", json=env.body(expires_at=naive_past))
    default = env.client(SIGNAL_TTL_SECONDS=60).post("/api/signals/sell", json=env.body(symbol="NBIS"))
    from datetime import datetime
    left = (datetime.fromisoformat(default.get_json()["expires_at"])
            - datetime.now(timezone.utc)).total_seconds()
    return [
        ck("naive_past_expiry_treated_as_utc_expired", "expired", past.get_json().get("status")),
        ck("custom_ttl_60_window", True, 50 < left <= 60),
    ]


def intake_unknown_listener(env):
    body = env.body()
    bad = env.client(SIGNAL_HANDLERS="alert,execute").post("/api/signals/sell", json=body)
    retry = env.client().post("/api/signals/sell", json=body)
    return [
        ck("unknown_listener_500", 500, bad.status_code),
        ck("error_names_unknown", True, "unknown SIGNAL_HANDLERS" in bad.get_json().get("error", "")),
        ck("failed_signal_not_remembered_retry_alerts", "alerted", retry.get_json().get("status")),
        ck("exactly_one_alert", 1, len(env.alerts)),
    ]


def intake_guards_only_chain(env):
    out = env.client(SIGNAL_HANDLERS="").post("/api/signals/sell", json=env.body()).get_json()
    return [
        ck("guards_ran", ["dedupe", "freshness", "cooldown"], out.get("handlers")),
        ck("no_listener_no_status", None, out.get("status")),
        ck("no_alert_sent", 0, len(env.alerts)),
    ]


# ---------------------------------------------------------------------- chain

def chain_fresh_alerted(env):
    sig = env.make_signal(limit_price=950.0, market_hours="extended_hours", authorized=True)
    out = env.run_signal(sig)
    return [
        ck("status_alerted", "alerted", out.get("status")),
        ck("alerted_flag", True, out.get("alerted")),
        ck("handlers_full_order", ["dedupe", "freshness", "cooldown", "alert"], out.get("handlers")),
        ck("alert_text", f"[sell-signal] SELL 2 MU @ 950.0 (extended_hours) from ext-bot "
                        f"[authorized] — rsi>80 · id={sig.signal_id} → notify only", env.alerts[0]),
    ]


def chain_duplicate_does_not_extend_cooldown(env):
    chain = env.chain()
    first = env.make_signal()
    a = env.run_signal(first, chain)
    env.clock.advance(10)
    dup = env.run_signal(env.make_signal(signal_id=first.signal_id, symbol="NBIS"), chain)
    alerts_after_dup = len(env.alerts)
    env.clock.advance(291)  # 301s after the first alert; duplicate was at +10s
    fresh = env.run_signal(env.make_signal(), chain)
    return [
        ck("duplicate_flagged", True, dup.get("duplicate")),
        ck("duplicate_returns_original_symbol", "MU", dup.get("symbol")),
        ck("duplicate_keeps_original_handlers_quirk", a.get("handlers"), dup.get("handlers")),
        ck("duplicate_sent_no_alert", 1, alerts_after_dup),
        ck("cooldown_measured_from_first_not_duplicate", "alerted", fresh.get("status")),
    ]


def chain_expired(env):
    sig = env.make_signal(received_at=BASE_INSTANT + timedelta(seconds=301),
                          expires_at=BASE_INSTANT + timedelta(seconds=300))
    out = env.run_signal(sig)
    again = env.run_signal(sig)
    fresh_after = env.run_signal(env.make_signal())
    return [
        ck("status_expired_but_alerted", ("expired", True), (out.get("status"), out.get("alerted"))),
        ck("alert_says_expired_notify_only", True, "→ EXPIRED, notify only" in env.alerts[0]),
        ck("expired_result_remembered", True, again.get("duplicate")),
        ck("expired_does_not_cool_next", "alerted", fresh_after.get("status")),
    ]


def chain_freshness_boundary(env):
    sig = env.make_signal(received_at=BASE_INSTANT, expires_at=BASE_INSTANT)
    out = env.run_signal(sig)
    return [
        ck("received_eq_expires_not_expired", "alerted", out.get("status")),
        ck("no_expired_note", False, "EXPIRED" in env.alerts[0]),
    ]


def chain_cooldown_counts_and_independence(env):
    chain = env.chain()
    seq = [env.run_signal(env.make_signal(), chain).get("status"),
           env.run_signal(env.make_signal(), chain),
           env.run_signal(env.make_signal(), chain)]
    opposite = env.run_signal(env.make_signal(side="BUY"), chain)
    other = env.run_signal(env.make_signal(symbol="NBIS"), chain)
    return [
        ck("first_alerted", "alerted", seq[0]),
        ck("second_suppressed_repeats_1", ("suppressed", 1),
           (seq[1].get("status"), seq[1].get("repeats_in_window"))),
        ck("third_suppressed_repeats_2", ("suppressed", 2),
           (seq[2].get("status"), seq[2].get("repeats_in_window"))),
        ck("suppressed_handlers_stop_before_alert", ["dedupe", "freshness", "cooldown"],
           seq[1].get("handlers")),
        ck("opposite_side_independent", "alerted", opposite.get("status")),
        ck("other_symbol_independent", "alerted", other.get("status")),
        ck("alert_count_excludes_suppressed", 3, len(env.alerts)),
    ]


def chain_cooldown_after_window_reports_repeats(env):
    chain = env.chain()
    env.run_signal(env.make_signal(), chain)
    env.run_signal(env.make_signal(), chain)
    env.run_signal(env.make_signal(), chain)
    env.clock.advance(301)
    out = env.run_signal(env.make_signal(), chain)
    return [
        ck("alerted_after_window", "alerted", out.get("status")),
        ck("alert_reports_repeats", True, "(+2 repeats suppressed)" in env.alerts[-1]),
        ck("repeats_not_in_result", False, "repeats_in_window" in out),
    ]


def chain_suppressed_remembered_as_duplicate(env):
    chain = env.chain()
    env.run_signal(env.make_signal(), chain)  # alerted
    suppressed_id = env.make_signal().signal_id
    s1 = env.run_signal(env.make_signal(signal_id=suppressed_id), chain)
    dup = env.run_signal(env.make_signal(signal_id=suppressed_id), chain)
    s2 = env.run_signal(env.make_signal(), chain)
    return [
        ck("suppressed_first", ("suppressed", 1), (s1.get("status"), s1.get("repeats_in_window"))),
        ck("resend_is_duplicate_of_suppressed", (True, "suppressed", 1),
           (dup.get("duplicate"), dup.get("status"), dup.get("repeats_in_window"))),
        ck("resend_did_not_increment_cooldown", 2, s2.get("repeats_in_window")),
        ck("alerts_still_one", 1, len(env.alerts)),
    ]


def chain_listener_variants(env):
    guards = env.run_signal(env.make_signal(), env.chain(listeners=()))
    fresh_memory_signal = env.make_signal(side="BUY", symbol="NBIS")  # outside the guards run's cooldown slot
    double_out = env.run_signal(fresh_memory_signal, env.chain(listeners=("alert", "alert")))
    try:
        env.chain(listeners=("execute",))
        unknown = "no-error"
    except ValueError as e:
        unknown = str(e)
    return [
        ck("guards_only_handlers", ["dedupe", "freshness", "cooldown"], guards.get("handlers")),
        ck("guards_only_no_status", None, guards.get("status")),
        ck("double_alert_listener_runs_twice", 2, len(env.alerts)),
        ck("double_alert_handlers_listed_twice",
           ["dedupe", "freshness", "cooldown", "alert", "alert"], double_out.get("handlers")),
        ck("unknown_listener_raises", True, "unknown SIGNAL_HANDLERS" in unknown and "alert" in unknown),
    ]


# ------------------------------------------------------------------ producers

def prod_drawdown_threshold_sweep(env):
    def n(buy, mark):
        return len(check_option_drawdowns([opt(buy=buy, mark=mark)]))
    ev = check_option_drawdowns([opt(buy=2.0, mark=1.4)])[0]
    zero = check_option_drawdowns([opt(buy=2.0, mark=0.0)])[0]
    return [
        ck("drop_24pct_none", 0, n(2.0, 1.52)),
        ck("drop_exactly_25pct_none", 0, n(2.0, 1.50)),
        ck("drop_just_over_25pct_alerts", 1, n(2.0, 1.49)),
        ck("drift_fraction", 0.30, round(ev.drift_pct, 4)),
        ck("symbol_is_contract_key", "SPY CALL 500.0 2026-10-17", ev.symbol),
        ck("metadata_carries_prices_qty",
           {"purchase_price": 2.0, "mark_price": 1.4, "quantity": 2.0}, ev.metadata),
        ck("mark_zero_is_full_drawdown_critical", (1.0, "critical"),
           (round(zero.drift_pct, 4), zero.severity)),
    ]


def prod_drawdown_skips_and_mixed(env):
    positions = [
        opt(buy=2.0, mark=0.5, short=True),          # short premium: skip
        opt(buy=0, mark=0.5),                          # no purchase basis
        opt(buy=2.0, mark=None),                       # no mark
        {"chain_symbol": "X"},                         # missing prices
        opt(sym="AMD", strike=470, buy=10.0, mark=5.0),  # -50% breach
        opt(sym="MU", strike=900, buy=5.0, mark=4.9),    # -2% fine
    ]
    ev = check_option_drawdowns(positions)
    return [
        ck("only_breaching_long_alerts", 1, len(ev)),
        ck("breacher_symbol", "AMD CALL 470 2026-10-17", ev[0].symbol),
    ]


def prod_mental_stop_tiers(env):
    ev39, st = check_mental_stops(positions(mark=1.22), {}, D)    # -39%
    state39 = st.get("NBIS CALL 230 2026-11-20")
    ev0, st = check_mental_stops(positions(mark=1.20), st, D)     # -40%
    silent, st = check_mental_stops(positions(mark=1.20), st, D)
    ev1, st = check_mental_stops(positions(mark=0.80), st, D)     # -60%
    ev2, _ = check_mental_stops(positions(mark=0.40), st, D)      # -80%
    return [
        ck("below_first_tier_silent_state_minus1", ([], -1), (ev39, state39)),
        ck("tier0_at_exactly_40pct", (1, 0.40, 0.40),
           (len(ev0), ev0[0].metadata["tier"], round(ev0[0].drift_pct, 4))),
        ck("same_tier_silent", [], silent),
        ck("tier1_at_60pct", (1, 0.60), (len(ev1), ev1[0].metadata["tier"])),
        ck("tier2_at_80pct", (1, 0.80), (len(ev2), ev2[0].metadata["tier"])),
        ck("event_type", RiskEventType.OPTION_MENTAL_STOP, ev0[0].event_type),
    ]


def prod_mental_stop_jump_and_cutoff(env):
    jump, _ = check_mental_stops(positions(mark=0.30), {}, D)     # -85% straight in
    at_cutoff, _ = check_mental_stops(positions(mark=0.30), {}, date(2026, 11, 23))
    after, state = check_mental_stops(positions(mark=0.30), {"x": 1}, date(2026, 11, 24))
    return [
        ck("jump_emits_one_deepest_tier_only", (1, 0.80),
           (len(jump), jump[0].metadata["tier"])),
        ck("cutoff_day_still_active", 1, len(at_cutoff)),
        ck("day_after_cutoff_silent_state_unchanged", ([], {"x": 1}), (after, state)),
    ]


def prod_mental_stop_rearm_band(env):
    _, st = check_mental_stops(positions(mark=0.80), {}, D)          # -60% tier1 alerted
    ev_a, st = check_mental_stops(positions(mark=0.90), st, D)        # -55%: inside rearm band
    ev_b, st = check_mental_stops(positions(mark=0.70), st, D)        # -65%: still tier1, silent
    ev_c, st = check_mental_stops(positions(mark=1.10), st, D)        # -45%: rearms to tier0
    ev_d, _ = check_mental_stops(positions(mark=0.70), st, D)         # -65%: re-alerts tier1
    _, st2 = check_mental_stops(positions(mark=1.20), {}, D)          # -40% tier0
    ev_e, st2 = check_mental_stops(positions(mark=1.50), st2, D)      # -25%: full rearm
    ev_f, _ = check_mental_stops(positions(mark=1.20), st2, D)        # -40%: alerts again
    return [
        ck("inside_rearm_band_silent", [], ev_a),
        ck("no_repeat_inside_band", [], ev_b),
        ck("recovery_to_45pct_silent_rearms_tier0", [], ev_c),
        ck("rebreach_after_rearm_alerts_tier1", (1, 0.60),
           (len(ev_d), ev_d[0].metadata["tier"])),
        ck("full_recovery_then_rebreach_alerts", 1, len(ev_f)),
    ]


def prod_mental_stop_spread(env):
    spread = [opt("AMD", 470, 19.65, 5.0, qty=1.0, exp="2026-11-20"),
              opt("AMD", 510, 6.85, 0.5, qty=1.0, short=True, exp="2026-11-20")]
    units = group_positions(spread)
    ev, _ = check_mental_stops(spread, {}, D)
    orphan_short = group_positions([opt("AMD", 510, 6.85, 0.5, short=True, exp="2026-11-20")])
    return [
        ck("vertical_is_one_unit", 1, len(units)),
        ck("spread_key", True, units[0]["key"].endswith("470/510 2026-11-20 SPREAD")),
        ck("spread_net_cost", 12.80, round(units[0]["cost"], 2)),
        ck("spread_loss_tier", (1, 0.60), (len(ev), ev[0].metadata["tier"])),
        ck("orphan_short_never_tracked", [], orphan_short),
    ]


CFG = IndexConfig(shadow_symbol="BTC.shadow", etf_symbol="BTC",
                  crypto_symbol="BTC/USD", last_close=31.05, btc_at_close=70_000)
CFG_NONE = IndexConfig(shadow_symbol="BTC.shadow", etf_symbol="BTC",
                       crypto_symbol="BTC/USD", last_close=None, btc_at_close=None)


def prod_shadow_drift(env):
    below = check_shadow_drift(75_500, CFG)       # +7.86%
    exact = check_shadow_drift(75_600, CFG)       # +8.00%
    above = check_shadow_drift(78_000, CFG)       # +11.4%
    down = check_shadow_drift(60_000, CFG)        # -14.3%
    return [
        ck("no_close_no_event", None, check_shadow_drift(78_000, CFG_NONE)),
        ck("below_8pct_none", None, below),
        ck("exactly_8pct_emits", True, exact is not None),
        ck("above_direction", "above", above.metadata["direction"]),
        ck("below_direction", "below", down.metadata["direction"]),
        ck("asset_type_shadow", AssetType.SHADOW_EQUITY, above.metadata["asset_type"]),
        ck("drift_is_absolute", True, down.drift_pct > 0),
    ]


def prod_shadow_order_drift(env):
    def order(side, px, sym="BTC", oid="ord-1"):
        return {"id": oid, "symbol": sym, "side": side, "limit_price": px, "qty": 10}
    up = check_order_shadow_drift(78_000, CFG, [order("BUY", 31.00)])
    down_sell = check_order_shadow_drift(55_000, CFG, [order("SELL", 31.00)])
    down_buy = check_order_shadow_drift(55_000, CFG, [order("BUY", 31.00)])
    ignored = check_order_shadow_drift(78_000, CFG, [
        order("BUY", 31.00, sym="AAPL"), {"id": "x", "symbol": "BTC", "side": "BUY",
                                          "limit_price": None, "qty": 1},
        order("BUY", 0)])
    return [
        ck("buy_below_projected_gap_fill", "gap_fill", up[0].metadata["risk_classification"]),
        ck("sell_above_projected_no_fill", "no_fill", down_sell[0].metadata["risk_classification"]),
        ck("buy_above_projected_diverged", "diverged", down_buy[0].metadata["risk_classification"]),
        ck("non_etf_and_bad_limits_ignored", [], ignored),
        ck("order_metadata_carried", ("ord-1", 31.00, 10.0),
           (up[0].metadata["order_id"], up[0].metadata["limit_price"], up[0].metadata["quantity"])),
    ]


# ------------------------------------------------------------------- dispatch

def dispatch_severity_boundaries(env):
    got = {d: risk_event(drift=d).severity for d in (0.0, 0.079, 0.08, 0.149, 0.15, 0.9)}
    return [
        ck("severity_buckets", {0.0: "info", 0.079: "info", 0.08: "warning",
                                0.149: "warning", 0.15: "critical", 0.9: "critical"}, got),
    ]


def dispatch_routing(env):
    subj = RiskSubject()
    glob, depeg, draw = RecordingObserver(), RecordingObserver(), RecordingObserver()
    subj.attach(glob)
    subj.attach(depeg, RiskEventType.PRICE_DEPEG)
    subj.attach(draw, RiskEventType.OPTION_DRAWDOWN)
    subj.notify(risk_event(RiskEventType.PRICE_DEPEG, drift=0.1))
    subj.notify(risk_event(RiskEventType.OPTION_DRAWDOWN, drift=0.3))
    subj.notify(risk_event(RiskEventType.POSITION_LIMIT, drift=0.1))
    return [
        ck("global_receives_all", 3, len(glob.events)),
        ck("typed_depeg_only", 1, len(depeg.events)),
        ck("typed_drawdown_only", 1, len(draw.events)),
        ck("typed_event_types", [RiskEventType.OPTION_DRAWDOWN],
           [e.event_type for e in draw.events]),
    ]


def dispatch_exception_isolation(env):
    subj = RiskSubject()
    bad, good = RecordingObserver(raise_on_event=True), RecordingObserver()
    subj.attach(bad)
    subj.attach(good)
    subj.notify(risk_event())
    subj.set_price("BTC", 123.0)  # neither raises on update here
    bad_upd = RecordingObserver(raise_on_update=True)
    subj.attach(bad_upd)
    subj.set_price("BTC", 124.0)
    return [
        ck("raising_observer_does_not_block_others", 1, len(good.events)),
        ck("price_broadcast_reaches_survivors", [("BTC", 123.0), ("BTC", 124.0)], good.updates),
        ck("raising_price_observer_was_called_and_isolated", [("BTC", 124.0)], bad_upd.updates),
    ]


def dispatch_detach_and_replay(env):
    subj = RiskSubject()
    a, b = RecordingObserver(), RecordingObserver()
    subj.attach(a, RiskEventType.PRICE_DEPEG)
    subj.attach(a)  # second registration: global
    subj.attach(b)
    subj.notify_observers()  # no last event yet: no-op
    subj.notify(risk_event(drift=0.1))
    subj.detach(a)
    subj.notify(risk_event(drift=0.2))
    late = RecordingObserver()
    subj.attach(late)
    subj.notify_observers()  # replays last event to everyone attached
    return [
        ck("double_registration_double_delivery", 2, len(a.events)),
        ck("replay_noop_before_first_event_then_counts", 3, len(b.events)),  # 2 notifies + replay
        ck("detach_removes_all_registrations", 2, len(a.events)),
        ck("late_observer_gets_replay_only", 1, len(late.events)),
    ]


# ------------------------------------------------------------------ observers

def observers_alert_formatting(env):
    alert = AlertObserver()
    alert.on_risk_event(check_option_drawdowns([opt(buy=2.0, mark=1.4)])[0])
    alert.on_risk_event(risk_event(drift=0.20, message="depeg!", snapshot_key="snap/1"))
    alert.on_risk_event(risk_event(drift=0.10, message="soft"))
    alert.on_risk_event(risk_event(drift=0.01, message="meh"))
    zero_buy = risk_event(RiskEventType.OPTION_DRAWDOWN, symbol="Z", drift=0.3,
                          metadata={"purchase_price": 0, "mark_price": 1.0, "quantity": 1})
    alert.on_risk_event(zero_buy)
    texts = env.risk_alerts
    return [
        ck("option_event_penguin_text",
           "🐧 SPY CALL 500.0 2026-10-17 x2\nBuy $2.00 → Now $1.40 (-30%, $-120)", texts[0][0]),
        ck("option_event_bypasses_debounce", True, texts[0][1].get("bypass_debounce")),
        ck("critical_generic_text",
           "🚨 CRITICAL Risk DQ — Price Depeg\nSymbol: BTC\nDrift: 20.00%\n"
           "Severity: critical\nSnapshot: snap/1\ndepeg!", texts[1][0]),
        ck("critical_bypasses_debounce", True, texts[1][1].get("bypass_debounce")),
        ck("warning_prefix_no_bypass", ("⚠️ WARNING", False),
           (texts[2][0].split(" ")[0] + " " + texts[2][0].split(" ")[1], texts[2][1].get("bypass_debounce"))),
        ck("info_prefix_no_bypass", ("ℹ️ INFO", False),
           (texts[3][0].split(" ")[0] + " " + texts[3][0].split(" ")[1], texts[3][1].get("bypass_debounce"))),
        ck("zero_buy_falls_back_to_generic", True, "Risk DQ" in texts[4][0]),
    ]


def observers_rebalancer_shadow(env):
    reb = RebalancerObserver()
    reb.on_risk_event(risk_event(drift=0.116, metadata={
        "asset_type": AssetType.SHADOW_EQUITY, "order_id": "ord-1", "side": "BUY",
        "limit_price": 31.0, "projected_price": 33.534, "quantity": 10}))
    orders, cancels = reb.drain()
    reb.on_risk_event(risk_event(drift=0.116, metadata={  # string asset_type also matches
        "asset_type": "shadow_equity", "order_id": "ord-2", "side": "SELL", "limit_price": 31.0}))
    orders2, cancels2 = reb.drain()
    reb.on_risk_event(risk_event(drift=0.116, metadata={  # no order_id: nothing
        "asset_type": AssetType.SHADOW_EQUITY, "projected_price": 33.0}))
    orders3, cancels3 = reb.drain()
    return [
        ck("shadow_cancel_queued", ("ord-1", "shadow_depeg:11.60%"),
           (cancels[0]["order_id"], cancels[0]["reason"])),
        ck("shadow_replacement_at_projected", (33.53, "limit", 10),
           (orders[0]["limit_price"], orders[0]["order_type"], orders[0]["quantity"])),
        ck("string_asset_type_matches_cancel_only", (0, 1), (len(orders2), len(cancels2))),
        ck("missing_order_id_no_action", ([], []), (orders3, cancels3)),
        ck("drain_clears", ([], []), reb.drain()),
    ]


def observers_rebalancer_drift(env):
    reb = RebalancerObserver()
    reb.on_risk_event(risk_event(drift=0.2, metadata={"position_qty": 7}))
    reb.on_risk_event(risk_event(drift=0.2, metadata={"position_qty": 0}))
    reb.on_risk_event(risk_event(RiskEventType.OPTION_DRAWDOWN, drift=0.5,
                                 metadata={"position_qty": 7}))
    orders, cancels = reb.drain()
    return [
        ck("depeg_flattens_with_market_sell",
           ("SELL", "market", 7, None),
           (orders[0]["side"], orders[0]["order_type"], orders[0]["quantity"], orders[0]["limit_price"])),
        ck("zero_qty_and_non_depeg_ignored", ([], 1), (cancels, len(orders))),
    ]


def observers_drawdown_loop(env):
    subj = RiskSubject()
    subj.attach(AlertObserver())
    events = check_option_drawdowns([opt(buy=2.0, mark=1.4)])
    alive = alert_option_drawdowns(events, set(), subj)
    alive = alert_option_drawdowns(events, alive, subj)      # still breaching: silent
    alive = alert_option_drawdowns([], alive, subj)          # recovered: re-armed
    alive = alert_option_drawdowns(events, alive, subj)      # breaches again: alerts
    return [
        ck("alerts_once_per_breach_plus_rebreach", 2, len(env.risk_alerts)),
        ck("still_breaching_set", {"SPY CALL 500.0 2026-10-17"}, alive),
    ]


# ------------------------------------------------------------------------ e2e

def e2e_positions_to_alerts(env):
    subj = RiskSubject()
    subj.attach(AlertObserver())
    book = [opt(buy=2.0, mark=1.4), opt(sym="MU", buy=5.0, mark=4.9)]
    alive = alert_option_drawdowns(check_option_drawdowns(book), set(), subj)
    ms_events, _ = check_mental_stops(positions(mark=1.10), {}, D)  # -45%
    for e in ms_events:
        subj.notify(e)
    return [
        ck("one_drawdown_alert", 1, len(env.risk_alerts) - len(ms_events)),
        ck("mental_stop_alert_text", True,
           env.risk_alerts[-1][0].startswith("🐧 NBIS CALL 230 2026-11-20 x1")),
        ck("drawdown_alive_set", {"SPY CALL 500.0 2026-10-17"}, alive),
    ]


def e2e_shadow_depeg_to_rebalance_and_alert(env):
    subj = RiskSubject()
    reb = RebalancerObserver()
    subj.attach(AlertObserver())
    subj.attach(reb)
    events = check_order_shadow_drift(78_000, CFG, [
        {"id": "ord-1", "symbol": "BTC", "side": "BUY", "limit_price": 31.00, "qty": 10}])
    for e in events:
        subj.notify(e)
    orders, cancels = reb.drain()
    text, kw = env.risk_alerts[0]
    return [
        ck("one_event_produced", 1, len(events)),
        ck("warning_alert_sent_no_bypass", ("⚠️ WARNING", False),
           (text.split(" ")[0] + " " + text.split(" ")[1], kw.get("bypass_debounce"))),
        ck("cancel_and_replace_queued", (1, 1), (len(cancels), len(orders))),
        ck("replacement_price_is_projected", round(events[0].metadata["projected_price"], 2),
           orders[0]["limit_price"]),
    ]


def e2e_api_sequence_over_virtual_time(env):
    c = env.client()
    first = env.post(c)
    env.post(c)  # suppressed
    env.clock.advance(301)
    after = env.post(c)
    return [
        ck("sequence_alert_suppress_alert", ("alerted", "alerted"),
           (first.get_json().get("status"), after.get_json().get("status"))),
        ck("second_alert_reports_repeat", True, "(+1 repeats suppressed)" in env.alerts[-1]),
        ck("alerts_total_two", 2, len(env.alerts)),
    ]


def chain_dedupe_ttl_expiry(env):
    chain = env.chain(ttl=60, cooldown=300)
    sig = env.make_signal()
    env.run_signal(sig, chain)
    env.clock.advance(30)
    dup = env.run_signal(sig, chain)
    env.clock.advance(31)  # 61s after first: dedupe entry evicted, cooldown still live
    again = env.run_signal(sig, chain)
    return [
        ck("within_ttl_duplicate", True, dup.get("duplicate")),
        ck("after_ttl_treated_fresh_but_cooldown_suppresses",
           (False, "suppressed", 1),
           (bool(again.get("duplicate")), again.get("status"), again.get("repeats_in_window"))),
    ]


CASES = [
    Case("intake_valid_sell_unauthed", "intake", ("intake",), intake_valid_sell),
    Case("intake_valid_buy_authorized", "intake", ("intake", "auth"), intake_valid_buy_authorized),
    Case("intake_auth_reported_not_enforced", "intake", ("intake", "auth", "quirk"), intake_auth_reported_not_enforced),
    Case("intake_unknown_side_and_case", "intake", ("intake", "validation"), intake_unknown_side_and_case),
    Case("intake_guid_rules", "intake", ("intake", "validation"), intake_guid_rules),
    Case("intake_validation_sweep", "intake", ("intake", "validation"), intake_validation_sweep),
    Case("intake_coercions", "intake", ("intake", "validation"), intake_coercions),
    Case("intake_expiry_rules", "intake", ("intake", "freshness"), intake_expiry_rules),
    Case("intake_unknown_listener_500", "intake", ("intake", "chain"), intake_unknown_listener),
    Case("intake_guards_only_chain", "intake", ("intake", "chain", "quirk"), intake_guards_only_chain),
    Case("chain_fresh_alerted", "chain", ("chain",), chain_fresh_alerted),
    Case("chain_duplicate_does_not_extend_cooldown", "chain", ("chain", "dedupe", "cooldown", "sequences"), chain_duplicate_does_not_extend_cooldown),
    Case("chain_dedupe_ttl_expiry", "chain", ("chain", "dedupe", "cooldown", "boundaries"), chain_dedupe_ttl_expiry),
    Case("chain_expired", "chain", ("chain", "freshness"), chain_expired),
    Case("chain_freshness_boundary", "chain", ("chain", "freshness", "boundaries"), chain_freshness_boundary),
    Case("chain_cooldown_counts_and_independence", "chain", ("chain", "cooldown"), chain_cooldown_counts_and_independence),
    Case("chain_cooldown_after_window_reports_repeats", "chain", ("chain", "cooldown", "sequences"), chain_cooldown_after_window_reports_repeats),
    Case("chain_suppressed_remembered_as_duplicate", "chain", ("chain", "dedupe", "cooldown", "quirk"), chain_suppressed_remembered_as_duplicate),
    Case("chain_listener_variants", "chain", ("chain", "quirk"), chain_listener_variants),
    Case("prod_drawdown_threshold_sweep", "risk-producers", ("producers", "thresholds", "boundaries"), prod_drawdown_threshold_sweep),
    Case("prod_drawdown_skips_and_mixed", "risk-producers", ("producers", "thresholds"), prod_drawdown_skips_and_mixed),
    Case("prod_mental_stop_tiers", "risk-producers", ("producers", "thresholds"), prod_mental_stop_tiers),
    Case("prod_mental_stop_jump_and_cutoff", "risk-producers", ("producers", "boundaries"), prod_mental_stop_jump_and_cutoff),
    Case("prod_mental_stop_rearm_band", "risk-producers", ("producers", "rearm", "sequences"), prod_mental_stop_rearm_band),
    Case("prod_mental_stop_spread", "risk-producers", ("producers",), prod_mental_stop_spread),
    Case("prod_shadow_drift", "risk-producers", ("producers", "thresholds", "boundaries"), prod_shadow_drift),
    Case("prod_shadow_order_drift", "risk-producers", ("producers", "thresholds"), prod_shadow_order_drift),
    Case("dispatch_severity_boundaries", "risk-dispatch", ("dispatch", "severity", "boundaries"), dispatch_severity_boundaries),
    Case("dispatch_routing", "risk-dispatch", ("dispatch", "routing"), dispatch_routing),
    Case("dispatch_exception_isolation", "risk-dispatch", ("dispatch", "isolation"), dispatch_exception_isolation),
    Case("dispatch_detach_and_replay", "risk-dispatch", ("dispatch", "routing", "quirk"), dispatch_detach_and_replay),
    Case("observers_alert_formatting", "risk-observers", ("observers", "formatting", "severity"), observers_alert_formatting),
    Case("observers_rebalancer_shadow", "risk-observers", ("observers", "rebalance"), observers_rebalancer_shadow),
    Case("observers_rebalancer_drift", "risk-observers", ("observers", "rebalance"), observers_rebalancer_drift),
    Case("observers_drawdown_loop", "risk-observers", ("observers", "rearm", "sequences"), observers_drawdown_loop),
    Case("e2e_positions_to_alerts", "e2e", ("e2e", "producers", "observers"), e2e_positions_to_alerts),
    Case("e2e_shadow_depeg_to_rebalance_and_alert", "e2e", ("e2e", "producers", "observers", "rebalance"), e2e_shadow_depeg_to_rebalance_and_alert),
    Case("e2e_api_sequence_over_virtual_time", "e2e", ("e2e", "intake", "cooldown", "sequences"), e2e_api_sequence_over_virtual_time),
]
