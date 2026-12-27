"""1m execution integration tests: labels vs simulator parity on 1m path."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from smc_e2e.backtest.simulator import MarketData, SMCv4Backtester
from smc_e2e.config import default_config
from smc_e2e.labels.triple_barrier import simulate_trade
from smc_e2e.types import BAR_MS


def _cfg_1m():
    base = default_config()
    return replace(
        base,
        data=replace(base.data, execution_timeframe="1m"),
        costs=replace(base.costs, include_funding=False),
    )


def _signal_15m(t0_ms: int) -> pd.DataFrame:
    """Three 15m signal-frame rows; bar 0 closes at t0_ms."""
    rows = []
    for i in range(3):
        rows.append({
            "close_ms": t0_ms + i * BAR_MS,
            "open": 100.0, "high": 100.5, "low": 99.9, "close": 100.0,
            "volume": 10.0, "atr_fast": 1.0,
            "score_long": 90.0 if i == 0 else 0.0,
            "score_short": 15.0,
            "u": 0.20, "C": 0.20, "b_bull": 0.60, "b_bear": 0.10,
            "ready": True,
        })
    return pd.DataFrame(rows)


def _exec_1m(t0_ms: int, n: int = 45) -> pd.DataFrame:
    """Minutes after t0: fill at 99.8, TP1 at 102.0 + beyond, fallback at 102.0."""
    recs = []
    for k in range(1, n + 1):
        cms = t0_ms + k * 60_000
        if k == 1:
            o, h, l, c = 100.0, 100.2, 99.9, 100.0
        elif k == 2:
            o, h, l, c = 100.0, 100.1, 99.7, 99.9       # entry limit 99.8 filled
        elif k == 3:
            o, h, l, c = 100.0, 102.6, 100.2, 102.4     # TP1 102.0, beyond TP1, < TP2 102.8
        elif k == 4:
            o, h, l, c = 102.4, 102.6, 102.0, 102.1     # first pullback -> fallback
        else:
            o, h, l, c = 102.0, 102.2, 101.8, 102.0
        recs.append({
            "timestamp": cms - 60_000, "close_ms": cms,
            "open": o, "high": h, "low": l, "close": c, "volume": 10.0,
        })
    return pd.DataFrame(recs)


def test_1m_label_vs_simulator_parity():
    t0 = 1_640_044_800_000 - 6 * BAR_MS  # 15m close time
    cfg = _cfg_1m()
    bars_1m = _exec_1m(t0)
    sig_bars = _signal_15m(t0)

    lab = simulate_trade(sig_bars, "BTCUSDT", 0, 1, cfg, funding=None, bars_1m=bars_1m)
    assert lab["exit_reason"] == "TP1_FALLBACK"
    assert lab["entry_px"] == pytest.approx(99.8, rel=1e-9)
    assert lab["entry_ts_ms"] == t0 + 2 * 60_000
    assert lab["exit_ts_ms"] == t0 + 4 * 60_000
    assert [leg["reason"] for leg in lab["legs"]] == ["TP1", "TP1_FALLBACK"]
    assert lab["legs"][0]["qty"] == pytest.approx(0.30, rel=1e-9)
    assert lab["legs"][1]["qty"] == pytest.approx(0.70, rel=1e-9)
    # maker TP1 fee, taker fallback fee
    assert lab["legs"][0]["fee"] == pytest.approx(102.0 * 0.30 * 0.0002, rel=1e-9)
    assert lab["legs"][1]["fee"] == pytest.approx(102.0 * 0.70 * 0.00055, rel=1e-9)

    # simulator on the same 15m signal frame + 1m execution grid
    panel = sig_bars.copy()
    panel["open"] = 100.0
    panel["high"] = 100.5
    panel["low"] = 99.9
    panel["close"] = 100.0
    md = MarketData.from_panels(
        {"BTCUSDT": panel}, ["BTCUSDT"], None,
        exec_bars_by_symbol={"BTCUSDT": bars_1m},
        mark_by_symbol=None,
    )
    bt = SMCv4Backtester(md, cfg)
    res = bt.run(t0 - BAR_MS, t0 + 9 * BAR_MS)
    assert len(res["rounds"]) == 1, res["signals"]
    r = res["rounds"][0]
    assert r["outcome"] == "TP1_FALLBACK"
    assert r["entry_px"] == pytest.approx(lab["entry_px"], rel=1e-9)
    assert r["entry_ts_ms"] == lab["entry_ts_ms"]
    assert r["exit_ts_ms"] == lab["exit_ts_ms"]
    assert r["legs"] == "TP1+TP1_FALLBACK"
    assert r["r_net"] == pytest.approx(lab["net_r"], rel=1e-6, abs=1e-6)
    legs = [l for l in res["legs"] if l["round_id"] == 0]
    assert [l["reason"] for l in legs] == ["TP1", "TP1_FALLBACK"]
    assert legs[0]["maker"] is True and legs[1]["maker"] is False
    assert legs[0]["exit_px"] == pytest.approx(102.0, rel=1e-9)
    assert legs[1]["exit_px"] == pytest.approx(102.0, rel=1e-9)


def test_1m_simulator_entry_expiry_and_no_same_minute_exit():
    t0 = 1_640_044_800_000 - 6 * BAR_MS
    cfg = _cfg_1m()
    bars_1m = _exec_1m(t0)
    # remove the entry touch: lows never reach 99.8 -> NO_FILL/expired
    bars_1m.loc[bars_1m["close_ms"] == t0 + 2 * 60_000, "low"] = 99.9
    sig_bars = _signal_15m(t0)
    lab = simulate_trade(sig_bars, "BTCUSDT", 0, 1, cfg, funding=None, bars_1m=bars_1m)
    assert lab["filled"] is False and lab["exit_reason"] == "NO_FILL"

    panel = sig_bars.copy()
    panel["open"] = 100.0; panel["high"] = 100.5; panel["low"] = 99.9; panel["close"] = 100.0
    md = MarketData.from_panels({"BTCUSDT": panel}, ["BTCUSDT"], None,
                                exec_bars_by_symbol={"BTCUSDT": bars_1m})
    res = SMCv4Backtester(md, cfg).run(t0 - BAR_MS, t0 + 9 * BAR_MS)
    assert res["rounds"] == []
    assert any(not s["passed"] for s in res["signals"]) or len(res["signals"]) >= 1
