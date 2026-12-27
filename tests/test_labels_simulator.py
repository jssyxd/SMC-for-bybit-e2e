"""Triple-barrier labels, simulator and risk-engine tests on synthetic fixtures."""
from __future__ import annotations

import dataclasses

import numpy as np
import pandas as pd
import pytest

from smc_e2e.backtest.simulator import MarketData, SMCv4Backtester
from smc_e2e.config import WalkForwardConfig, default_config
from smc_e2e.evaluation.walkforward import matured_mask
from smc_e2e.labels.triple_barrier import simulate_trade
from smc_e2e.risk.engine import BYBIT_SPECS, RiskEngine, calc_order_qty, split_exit_qty
from smc_e2e.types import BAR_MS


def _bars(rows, atr=1.0, start_ms=1_640_044_800_000 - 6 * BAR_MS):
    """Build a bars dataframe with constant atr_fast from (o,h,l,c) tuples."""
    recs = []
    for i, (o, h, l, c) in enumerate(rows):
        ts = start_ms + i * BAR_MS
        recs.append({"timestamp": ts, "close_ms": ts + BAR_MS, "open": o, "high": h, "low": l,
                     "close": c, "volume": 10.0, "atr_fast": atr})
    return pd.DataFrame(recs)


def _round_ts(ms: int) -> int:
    """Align synthetic timestamps to the 8h funding grid for funding tests."""
    step = 8 * 3600 * 1000
    return (ms // step) * step


def test_label_tp1_tp2_long_and_no_same_bar_entry():
    # signal bar 0 close=100; limit = 100 - 0.2*1 = 99.8; SL=98.3; TP1=102.05; TP2=102.8
    rows = [
        (100.0, 100.5, 99.9, 100.0),   # signal bar
        (100.0, 100.2, 99.5, 100.0),   # fill bar (limit 99.8 filled)
        (100.0, 103.5, 100.0, 103.0),  # TP1 + TP2 both hit
        (103.0, 103.5, 102.0, 103.0),
    ]
    b = _bars(rows)
    cfg = default_config()
    res = simulate_trade(b, "BTCUSDT", 0, 1, cfg, funding=None)
    assert res["filled"] is True
    assert res["entry_bar_idx"] == 1  # never same bar as signal
    assert abs(res["entry_px"] - 99.8) < 1e-9
    assert res["exit_reason"] == "TP1_TP2"
    assert res["win"] is True and res["net_r"] > 0
    assert res["valid"] is True
    assert res["outcome_close_ms"] == int(b["close_ms"].iloc[2])
    # V5: TP1 30% limit at 1.5R + TP2 70% market at 2.0R; BTC tick 0.1 -> TP1=102.0
    assert res["gross_r"] == pytest.approx(0.30 * (102.0 - 99.8) / 1.5 + 0.70 * (102.8 - 99.8) / 1.5, rel=1e-9)
    assert [leg["reason"] for leg in res["legs"]] == ["TP1", "TP2"]
    assert [leg["px"] for leg in res["legs"]] == [pytest.approx(102.0, rel=1e-9), pytest.approx(102.8, rel=1e-9)]
    # TP1 is maker (2.0 bps) on 30%; TP2 is taker (5.5 bps) on 70%
    tp1_fee, tp2_fee = res["legs"][0]["fee"], res["legs"][1]["fee"]
    assert tp1_fee == pytest.approx(102.0 * 0.30 * 0.0002, rel=1e-9)
    assert tp2_fee == pytest.approx(102.8 * 0.70 * 0.00055, rel=1e-9)


def test_label_stop_loss_and_tp1_fallback_without_breakeven():
    # SL loss: fill at bar1, bar2 low breaks SL 98.3
    rows_sl = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (99.0, 99.5, 98.0, 98.5),
    ]
    b = _bars(rows_sl)
    cfg = default_config()
    r = simulate_trade(b, "BTCUSDT", 0, 1, cfg)
    assert r["exit_reason"] == "STOP_LOSS"
    assert r["win"] is False and r["net_r"] < -0.5  # roughly -1R minus fees

    # V5 TP1 fallback: bar2 hits TP1 and trades strictly beyond (high 102.6 < TP2
    # 102.8); bar3 first pullback to TP1 closes remaining 70% at TP1 (taker).
    rows_fb = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (100.0, 102.6, 100.2, 102.4),
        (102.4, 102.6, 102.0, 102.1),
    ]
    b2 = _bars(rows_fb)
    r2 = simulate_trade(b2, "BTCUSDT", 0, 1, cfg)
    assert r2["exit_reason"] == "TP1_FALLBACK"
    assert r2["win"] is True
    tick_tp1 = 102.0  # BTCUSDT price_increment 0.1 rounds 102.05 -> 102.0
    assert r2["gross_r"] == pytest.approx((tick_tp1 - 99.8) / 1.5, rel=1e-9)
    assert [leg["reason"] for leg in r2["legs"]] == ["TP1", "TP1_FALLBACK"]
    assert r2["legs"][0]["fee"] == pytest.approx(tick_tp1 * 0.30 * 0.0002, rel=1e-9)
    assert r2["legs"][1]["fee"] == pytest.approx(tick_tp1 * 0.70 * 0.00055, rel=1e-9)
    # TP1 exit without trading strictly beyond is NOT armed; original SL stays
    # (no breakeven move to entry): price can dip below entry before SL hits.
    rows_no_be = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (100.0, 102.0, 100.2, 102.0),  # touches TP1 exactly (tick 0.1), never beyond
        (102.0, 102.0, 99.6, 99.9),     # dips below entry, above SL 98.3
        (99.9, 100.0, 98.2, 98.5),      # original SL hit
    ]
    r3 = simulate_trade(_bars(rows_no_be), "BTCUSDT", 0, 1, cfg)
    assert r3["exit_reason"] == "TP1_STOP_LOSS"
    assert r3["outcome_idx"] == 4
    # 30% at TP1 (102.0 vs entry 99.8) and 70% at original SL 98.3 (tick-rounded)
    assert r3["win"] is False
    assert r3["gross_r"] == pytest.approx(
        0.30 * (102.0 - 99.8) / 1.5 + 0.70 * (98.3 - 99.8) / 1.5, rel=1e-9
    )

    # Adverse gap through TP1 on the fallback bar: stop-market fills at the
    # open (101.5), not optimistically at TP1 (102.0).
    rows_fb_gap = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (100.0, 102.6, 100.2, 102.4),
        (101.5, 101.8, 101.4, 101.6),
    ]
    r_gap = simulate_trade(_bars(rows_fb_gap), "BTCUSDT", 0, 1, cfg)
    assert r_gap["exit_reason"] == "TP1_FALLBACK"
    assert r_gap["legs"][1]["reason"] == "TP1_FALLBACK"
    assert r_gap["legs"][1]["px"] == pytest.approx(101.5, rel=1e-9)
    assert r_gap["gross_r"] == pytest.approx(
        0.30 * (102.0 - 99.8) / 1.5 + 0.70 * (101.5 - 99.8) / 1.5, rel=1e-9
    )


def test_label_conservative_sl_priority_and_unfilled():
    # bar2 touches both SL and TP1/TP2 -> conservative SL first
    rows = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (100.0, 103.5, 98.0, 100.0),
    ]
    b = _bars(rows)
    cfg = default_config()
    r = simulate_trade(b, "BTCUSDT", 0, 1, cfg)
    assert r["exit_reason"] == "STOP_LOSS" and r["win"] is False

    # unfilled: lows never reach the limit 99.8
    rows_no = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.5, 99.9, 100.0),
    ]
    r2 = simulate_trade(_bars(rows_no), "BTCUSDT", 0, 1, cfg)
    assert r2["filled"] is False and r2["exit_reason"] == "NO_FILL" and r2["valid"] is False


def test_label_short_and_funding_window_sign():
    # Short signal at 100: limit = 100 + 0.2 = 100.2; SL=101.7; TP1=98.05; TP2=97.2
    rows = [
        (100.0, 100.1, 99.5, 100.0),
        (100.0, 100.4, 99.8, 100.0),   # short limit 100.2 filled
        (100.0, 100.2, 97.0, 97.5),    # TP1 + TP2 hit
    ]
    b = _bars(rows)
    cfg = default_config()
    r_short = simulate_trade(b, "BTCUSDT", 0, -1, cfg)
    assert r_short["win"] is True and r_short["exit_reason"] == "TP1_TP2"

    # funding at the entry bar close (included) vs exit bar close (excluded)
    ts = [int(b["close_ms"].iloc[0]), int(b["close_ms"].iloc[1]), int(b["close_ms"].iloc[2])]
    funding = pd.DataFrame({
        "ts_event": [ts[0], ts[1], ts[2]],
        "funding_rate": [0.001, 0.001, 0.001],
        "funding_interval_hours": [8, 8, 8],
    })
    cfgf = dataclasses.replace(
        cfg, costs=dataclasses.replace(cfg.costs, include_funding=True, funding_interval_hours=8)
    )
    rl = simulate_trade(b, "BTCUSDT", 0, 1, cfgf, funding=funding)
    # long pays positive funding on the entry bar close only (exit bar excluded)
    assert rl["funding_r"] > 0
    # exact: remaining=1 qty at bar1 close=100, rate 0.001 -> cost 0.1 -> /1.5 R
    assert rl["funding_r"] == pytest.approx(0.1 / 1.5, rel=1e-9)
    rs = simulate_trade(b, "BTCUSDT", 0, -1, cfgf, funding=funding)
    assert rs["funding_r"] < 0  # short receives positive funding


def test_label_timeout_parity():
    cfg = default_config()
    cfg = dataclasses.replace(
        cfg, walkforward=dataclasses.replace(cfg.walkforward, label_max_hold_bars=2)
    )
    # fill at bar1, no exits, timeout after 2 bars held -> at bar3
    rows = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.5, 99.9, 100.0),
    ]
    r = simulate_trade(_bars(rows), "BTCUSDT", 0, 1, cfg)
    assert r["exit_reason"] == "TIMEOUT"
    assert r["outcome_idx"] == 3


def test_matured_mask_default_requires_valid_and_purge():
    df = pd.DataFrame({
        "ts_ms": [1000, 2000, 3000],
        "outcome_close_ms": [10 * BAR_MS, 20 * BAR_MS, 30 * BAR_MS],
        "filled": [True, False, True],
        "valid": [True, False, True],
    })
    # cutoff = 25 bars; purge 4 bars -> limit 21 bars -> rows 0 and 1 mature; row1 invalid -> excluded by default
    m = matured_mask(df, 25 * BAR_MS, purge_bars=4)
    assert m.tolist() == [True, False, False]
    m2 = matured_mask(df, 25 * BAR_MS, purge_bars=4, require_valid=False)
    assert m2.tolist() == [True, True, False]
    # cutoff exactly at outcome + purge boundary is inclusive
    m3 = matured_mask(df.iloc[[0]], 14 * BAR_MS, purge_bars=4)
    assert m3.tolist() == [True]
    m4 = matured_mask(df.iloc[[0]], 13 * BAR_MS, purge_bars=4)
    assert m4.tolist() == [False]


# ---------------- simulator tests ----------------

def _panel_from_rows(symbol_rows: dict[str, list[tuple]], start_ms: int) -> dict[str, pd.DataFrame]:
    panels = {}
    for sym, rows in symbol_rows.items():
        recs = []
        for i, (o, h, l, c) in enumerate(rows):
            ts = start_ms + i * BAR_MS
            recs.append({
                "close_ms": ts + BAR_MS, "open": o, "high": h, "low": l, "close": c,
                "volume": 10.0, "atr_fast": 1.0,
                "score_long": 100.0, "score_short": 15.0,
                "u": 0.20, "C": 0.20, "b_bull": 0.60, "b_bear": 0.10,
                "ready": True,
            })
        panels[sym] = pd.DataFrame(recs)
    return panels


def test_simulator_no_same_bar_entry_and_costs_funding():
    start = 1_640_044_800_000 - 6 * BAR_MS
    rows = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),   # pending fills here
        (100.0, 103.5, 100.0, 103.0),  # TP1+TP2
        (103.0, 103.5, 102.0, 103.0),
    ]
    panel = _panel_from_rows({"BTCUSDT": rows}, start)
    # funding settlement at the entry bar's close (ts of bar 1)
    entry_close_ms = int(panel["BTCUSDT"]["close_ms"].iloc[1])
    funding = {"BTCUSDT": pd.DataFrame({
        "ts_event": [entry_close_ms],
        "funding_rate": [0.001],
        "funding_interval_hours": [8],
    })}
    cfg = default_config()
    md = MarketData.from_panels(panel, ["BTCUSDT"], funding)
    bt = SMCv4Backtester(md, cfg)
    sig_ts = int(panel["BTCUSDT"]["close_ms"].iloc[0])

    def sig_fn(symbol, i, ts_ms, b):
        if i == 0:
            return (1, 80.0, 1.5, 1.0)
        return None

    res = bt.run(start, start + 10 * BAR_MS, signal_fn=sig_fn)
    assert len(res["rounds"]) == 1
    r = res["rounds"][0]
    assert r["entry_ts_ms"] == entry_close_ms  # bar 1, not the signal bar 0
    assert r["signal_ts_ms"] == sig_ts
    assert abs(r["entry_px"] - 99.8) < 1e-9
    assert r["outcome"] == "TP2" and r["win"] is True
    assert r["fees"] > 0
    assert r["qty_tp1"] < r["qty_tp2"]  # V5 30/70 split
    assert r["legs"] == "TP1+TP2"
    assert r["funding"] == pytest.approx(r["qty_total"] * 0.001 * 100.0, rel=0.05)
    assert r["funding_complete"] is True
    # no same-bar exit: exit is on bar 2 (index 2), strictly after entry bar 1
    assert r["exit_ts_ms"] == int(panel["BTCUSDT"]["close_ms"].iloc[2])


def test_simulator_fallback_and_gate_fn():
    start = 1_640_044_800_000 - 6 * BAR_MS
    rows = [
        (100.0, 100.5, 99.9, 100.0),   # signal bar
        (100.0, 100.2, 99.5, 100.0),   # pending fills at 99.8
        (100.0, 102.6, 100.2, 102.4),  # TP1 fills 30%, beyond TP1, below TP2
        (102.4, 102.6, 102.0, 102.1),  # first pullback to TP1 -> fallback 70%
    ]
    panel = _panel_from_rows({"BTCUSDT": rows}, start)
    panel["BTCUSDT"]["C"] = 0.30      # last row exactly at default c_max (fails strict <)
    panel["BTCUSDT"]["u"] = 0.30
    cfg = default_config()
    md = MarketData.from_panels(panel, ["BTCUSDT"], None)
    bt = SMCv4Backtester(md, cfg)

    # gate_fn can override the non-frozen u_max/c_max per bar/fold
    seen = {}
    def gate_fn(symbol, i, ts_ms):
        seen["called"] = True
        return (0.31, 0.31)
    res = bt.run(start, start + 10 * BAR_MS, gate_fn=gate_fn)
    assert seen.get("called")
    assert len(res["rounds"]) == 1
    r = res["rounds"][0]
    assert r["outcome"] == "TP1_FALLBACK"
    assert r["legs"] == "TP1+TP1_FALLBACK"
    assert r["win"] is True


def test_simulator_fallback_adverse_gap_fills_at_open():
    start = 1_640_044_800_000 - 6 * BAR_MS
    rows = [
        (100.0, 100.5, 99.9, 100.0),   # signal bar
        (100.0, 100.2, 99.5, 100.0),   # pending fills at 99.8
        (100.0, 102.6, 100.2, 102.4),  # TP1 fills 30%, beyond TP1, below TP2
        (101.5, 101.8, 101.4, 101.6),  # gap open below TP1 -> stop-market at 101.5
    ]
    panel = _panel_from_rows({"BTCUSDT": rows}, start)
    cfg = default_config()
    md = MarketData.from_panels(panel, ["BTCUSDT"], None)
    res = SMCv4Backtester(md, cfg).run(start, start + 10 * BAR_MS)
    assert len(res["rounds"]) == 1
    r = res["rounds"][0]
    assert r["outcome"] == "TP1_FALLBACK"
    assert r["legs"] == "TP1+TP1_FALLBACK"
    legs = [l for l in res["legs"] if l["round_id"] == 0]
    fb = [l for l in legs if l["reason"] == "TP1_FALLBACK"]
    assert len(fb) == 1
    assert fb[0]["exit_px"] == pytest.approx(101.5, rel=1e-9)
    assert r["win"] is True


def test_simulator_rule_gate_and_boundary_close():
    start = 1_640_044_800_000 - 6 * BAR_MS
    rows = [
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.2, 99.5, 100.0),
        (100.0, 100.5, 99.9, 100.0),
        (100.0, 100.5, 99.9, 100.0),
    ]
    panel = _panel_from_rows({"BTCUSDT": rows}, start)
    cfg = default_config()
    md = MarketData.from_panels(panel, ["BTCUSDT"], None)
    # gate blocked when C >= c_max -> no trades
    blocked = {k: v.copy() for k, v in panel.items()}
    blocked["BTCUSDT"]["C"] = 0.35
    md_b = MarketData.from_panels(blocked, ["BTCUSDT"], None)
    res_b = SMCv4Backtester(md_b, cfg).run(start, start + 10 * BAR_MS)
    assert res_b["rounds"] == []
    assert all(not s["passed"] for s in res_b["signals"])
    # baseline rule trades and force-closes open positions at window end
    res = SMCv4Backtester(md, cfg).run(start, start + 10 * BAR_MS)
    assert len(res["rounds"]) == 1
    r = res["rounds"][0]
    assert r["boundary_close"] is True
    assert r["outcome"] == "END_OF_WINDOW"


def test_risk_engine_cooldown_daily_halt_and_sizing():
    cfg = default_config()
    eng = RiskEngine(cfg)
    assert eng.can_enter("BTCUSDT", 10)
    for k in range(3):
        eng.on_round_closed("BTCUSDT", -1.0, 10 + k, 1000 + k)
    assert not eng.can_enter("BTCUSDT", 12)
    assert eng.can_enter("BTCUSDT", 60 + 1)  # last loss at bar 12 -> cooldown until bar 60
    assert eng.can_enter("ETHUSDT", 12)  # per-symbol cooldown
    assert eng.pre_trade_check("BTCUSDT", 0.01, 30000.0) is None
    assert eng.pre_trade_check("BTCUSDT", 0.0005, 30000.0) == "below_min_qty"
    assert eng.pre_trade_check("SOLUSDT", 1.0, 10.0).startswith("unsupported_symbol")
    assert eng.pre_trade_check("BTCUSDT", 0.01, 100.0) == "below_min_notional"
    # sizing: risk 1% of 100k / sl_dist 1000 = 1.0 BTC; margin cap 0.9*3*100k/30000 = 9
    qty = calc_order_qty(100000.0, 30000.0, 1000.0, cfg.risk, BYBIT_SPECS["BTCUSDT"])
    assert qty == pytest.approx(1.0)
    # risk-only bound: sl_dist 10000 -> 0.1 BTC (below margin cap 9)
    qty2 = calc_order_qty(100000.0, 30000.0, 10000.0, cfg.risk, BYBIT_SPECS["BTCUSDT"])
    assert qty2 == pytest.approx(0.1)
    tp1, tp2 = split_exit_qty(0.101, BYBIT_SPECS["BTCUSDT"], 0.30)
    assert tp1 + tp2 <= 0.101 + 1e-12 and tp1 > 0 and tp2 > 0
    assert tp1 == pytest.approx(0.03)
    assert tp2 == pytest.approx(0.071)
    # daily loss halt (optional live/demo overlay, off by default for research)
    eng_off = RiskEngine(cfg)
    eng_off.on_bar(1, 0, 100000.0)
    eng_off.on_round_closed("BTCUSDT", -4000.0, 1, 1000, update_streak=False)
    eng_off.on_bar(2, 1000, 96000.0)
    assert not eng_off.day_halt
    cfg_overlay = dataclasses.replace(
        cfg, risk=dataclasses.replace(cfg.risk, enable_daily_loss_limit=True, enable_kill_switch=True)
    )
    eng2 = RiskEngine(cfg_overlay)
    eng2.on_bar(1, 0, 100000.0)
    eng2.on_round_closed("BTCUSDT", -4000.0, 1, 1000, update_streak=False)
    eng2.on_bar(2, 1000, 96000.0)
    assert eng2.day_halt and not eng2.can_enter("ETHUSDT", 2)
    eng3 = RiskEngine(cfg_overlay)
    eng3.on_bar(1, 0, 100000.0)
    eng3.on_bar(2, 2000, 75000.0)  # 25% drawdown -> kill switch
    assert eng3.halted and not eng3.can_enter("BTCUSDT", 2)
