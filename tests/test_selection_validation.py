"""Tests for DSR/PBO diagnostics and monthly nested u_max/c_max selection."""
from __future__ import annotations

import dataclasses

import numpy as np
import pandas as pd
import pytest

from smc_e2e.config import load_config, default_config
from smc_e2e.evaluation.overfitting import (
    deflated_sharpe_ratio,
    pbo_cscv,
    probabilistic_sharpe_ratio,
)
from smc_e2e.evaluation.walkforward import generate_folds, parse_date_ms
from smc_e2e.selection_validation import (
    monthly_slice_metrics,
    select_gate_monthly,
    training_window_weights,
)
from smc_e2e.types import DAY_MS

T_MS = parse_date_ms("2024-01-01")


def _sv_cfg(**gate_overrides):
    cfg = load_config("configs/e2e_bybit.yaml")
    gt = dataclasses.replace(cfg.gate_tuning, **gate_overrides) if gate_overrides else cfg.gate_tuning
    return dataclasses.replace(cfg, gate_tuning=gt)


def _row(ts_ms: int, *, u: float, c: float, net_r: float, outcome_offset_days: float = 0.5,
         net_pnl: float | None = None) -> dict:
    pnl = float(net_r * 100.0) if net_pnl is None else float(net_pnl)
    return {
        "symbol": "BTCUSDT",
        "ts_ms": int(ts_ms),
        "u": float(u),
        "c": float(c),
        "net_r": float(net_r),
        "net_pnl": pnl,
        "win": bool(net_r > 0),
        "outcome_close_ms": int(ts_ms + outcome_offset_days * DAY_MS),
        "filled": True,
        "valid": True,
        "features_complete": True,
        "funding_complete": True,
    }


def _nested_df() -> pd.DataFrame:
    rows: list[dict] = []
    # Four calendar months with OOS halves -> 4 monthly periods for DSR/PBO.
    for month in ("2023-09", "2023-10", "2023-11", "2023-12"):
        base = parse_date_ms(f"{month}-01")
        for i in range(20):
            ts = base + (3 + i % 11) * DAY_MS + (i % 8) * 3_600_000  # IS days 4..14
            good = i < 12
            rows.append(_row(ts, u=0.22 if good else 0.42, c=0.18 if good else 0.30,
                             net_r=1.0 if good else -1.0, net_pnl=100.0 if good else -100.0))
        for i in range(10):
            ts = base + (18 + i % 6) * DAY_MS + (i % 5) * 3_600_000  # OOS days 19..23
            good = i < 7
            rows.append(_row(ts, u=0.22 if good else 0.42, c=0.18 if good else 0.30,
                             net_r=0.8 if good else -0.9, net_pnl=80.0 if good else -90.0))
    return pd.DataFrame(rows)


def test_training_window_weights_and_two_day_exclusion():
    cfg = _sv_cfg()
    ts = np.array([
        T_MS - 1 * DAY_MS,
        T_MS - 2 * DAY_MS,
        T_MS - 10 * DAY_MS,
        T_MS - 50 * DAY_MS,
        T_MS - 200 * DAY_MS,
        T_MS - 800 * DAY_MS,
    ], dtype=np.int64)
    w, memberships = training_window_weights(ts, T_MS, cfg)
    assert w[0] == 0.0 and w[1] == 0.0       # recent 2 days never trained on
    assert w[2] == pytest.approx(1.2)        # window1 + overlapping window3
    assert w[3] == pytest.approx(0.7)        # window2 + overlapping window3
    assert w[4] == pytest.approx(0.2)        # window3 only
    assert w[5] == 0.0                       # older than 730 days
    assert memberships["window1"][2] and memberships["window3"][2]
    assert memberships["window2"][3] and memberships["window3"][3]
    assert not memberships["window1"][3]
    # no score beyond 2-year cap
    assert not any(m[5] for m in memberships.values())


def test_nested_monthly_selection_ignores_future_and_immature_rows():
    cfg = _sv_cfg(min_trades=5)
    base = _nested_df()
    res = select_gate_monthly(base, cfg, T_MS, fold_index=3)
    assert res["reason"] == "selected"
    assert res["u_max"] == pytest.approx(0.25)
    assert res["c_max"] == pytest.approx(0.20)
    assert res["nested_oos"] is not None
    assert res["nested_oos"]["trades"] > 0
    assert res["nested_oos"]["win_rate"] == pytest.approx(1.0)
    assert res["dsr"] is not None and res["dsr"]["n_periods"] == 4
    assert res["pbo"] is not None and res["pbo"]["pbo"] is not None
    assert 0.0 <= res["pbo"]["pbo"] <= 1.0
    assert len(res["nested_trial_means"]) == len(cfg.gate_tuning.u_max_grid) * len(cfg.gate_tuning.c_max_grid)
    # windows include only before T-2d; window3 rows should be present
    wins = {w["name"]: w for w in res["window_stats"]["windows"]}
    assert wins["window1"]["rows"] > 0 and wins["window2"]["rows"] > 0 and wins["window3"]["rows"] > 0

    # Add a test-month row with huge performance; selection must be identical.
    future = _row(parse_date_ms("2024-01-05"), u=0.22, c=0.18, net_r=999.0, net_pnl=99999.0)
    res_future = select_gate_monthly(
        pd.concat([base, pd.DataFrame([future])], ignore_index=True),
        cfg, T_MS, fold_index=3,
    )
    assert res_future["u_max"] == res["u_max"]
    assert res_future["c_max"] == res["c_max"]
    assert res_future["trades"] == res["trades"]
    assert res_future["nested_oos"] == res["nested_oos"]
    assert res_future["dsr"]["dsr"] == res["dsr"]["dsr"]

    # Add a row whose signal is in-window but label exits inside last 2 days:
    # label maturity excludes it (no future peek via outcome_close_ms).
    immature_ts = parse_date_ms("2023-12-20")
    immature = {
        **_row(immature_ts, u=0.22, c=0.18, net_r=500.0, net_pnl=5000.0),
        "outcome_close_ms": T_MS - 1 * DAY_MS,
    }
    res_imm = select_gate_monthly(
        pd.concat([base, pd.DataFrame([immature])], ignore_index=True),
        cfg, T_MS, fold_index=3,
    )
    assert res_imm["u_max"] == res["u_max"] and res_imm["c_max"] == res["c_max"]
    assert res_imm["trades"] == res["trades"]


def test_half_month_is_oos_split_at_day_15_16():
    cfg = _sv_cfg(min_trades=1)
    rows = [
        _row(parse_date_ms("2023-12-15T12:00:00Z"), u=0.22, c=0.18, net_r=0.5),
        _row(parse_date_ms("2023-12-16T12:00:00Z"), u=0.22, c=0.18, net_r=0.5),
    ]
    res = select_gate_monthly(pd.DataFrame(rows), cfg, T_MS, fold_index=0)
    assert res["n_is_rows"] == 1 and res["n_oos_rows"] == 1
    # both rows fall in window1+window3; IS weight 1.2, OOS weight 1.2
    assert res["is_weight_sum"] == pytest.approx(1.2)
    assert res["nested_oos"]["trades"] == 1


def test_nested_selection_fallback_when_insufficient():
    cfg = _sv_cfg(min_trades=100000)
    res = select_gate_monthly(_nested_df(), cfg, T_MS, fold_index=0)
    assert res["reason"].startswith("insufficient_is_trades")
    assert res["u_max"] == pytest.approx(cfg.strategy.u_max)
    assert res["c_max"] == pytest.approx(cfg.strategy.c_max)
    assert res["nested_oos"] is None


def test_dsr_psr_bounds_and_determinism():
    rng = np.random.default_rng(7)
    trials = rng.normal(0.0, 1.0, size=(80, 12))
    trials[:, 0] = 0.20 + rng.normal(0.0, 0.10, size=80)
    dsr = deflated_sharpe_ratio(trials)
    assert 0.0 <= dsr["dsr"] <= 1.0 and 0.0 <= dsr["psr"] <= 1.0
    assert dsr["n_trials"] == 12 and dsr["n_periods"] == 80
    assert dsr["observed_sharpe"] > 0.5
    assert dsr["dsr"] == deflated_sharpe_ratio(trials)["dsr"]
    psr = probabilistic_sharpe_ratio(trials[:, 0])
    assert 0.0 <= psr["psr"] <= 1.0
    assert psr["psr"] > 0.9
    # one-column / short handling never NaN
    one = deflated_sharpe_ratio(trials[:, :1])
    assert 0.0 <= one["dsr"] <= 1.0 and one["n_trials"] == 1
    short = deflated_sharpe_ratio(np.array([[0.1], [0.2]]))
    assert short["n_periods"] == 2


def test_pbo_cscv_dominant_trial_and_bounds():
    rng = np.random.default_rng(3)
    trials = rng.normal(0.0, 1.0, size=(48, 6))
    trials[:, 2] = 1.0
    res = pbo_cscv(trials, n_blocks=8, seed=0)
    assert res["pbo"] == 0.0
    assert res["n_trials"] == 6 and res["n_blocks"] == 8
    assert res["n_splits"] == res["total_combinations"] == 70
    assert res["pass_50"] is True
    assert res == pbo_cscv(trials, n_blocks=8, seed=0)
    # too short -> explicit None reason, never crash
    tiny = pbo_cscv(np.zeros((3, 4)), n_blocks=8)
    assert tiny["pbo"] is None and "reason" in tiny


def test_monthly_slice_metrics_net_win_drawdown():
    cfg = _sv_cfg()
    wf = dataclasses.replace(cfg.walkforward, start="2022-04-01", end="2022-08-01",
                             train_months=1, val_months=1, test_months=1, step_months=1)
    folds = generate_folds(wf)
    assert len(folds) >= 2
    f0, f1 = folds[0], folds[1]
    rounds = [
        {"fold": f0.index, "symbol": "BTCUSDT", "net_pnl": 10.0, "gross_pnl": 12.0,
         "fees": 2.0, "funding": 0.0, "win": True, "r_net": 0.2, "exit_ts_ms": f0.test_start_ms + 1000},
        {"fold": f0.index, "symbol": "BTCUSDT", "net_pnl": -4.0, "gross_pnl": -3.0,
         "fees": 1.0, "funding": 0.0, "win": False, "r_net": -0.1, "exit_ts_ms": f0.test_start_ms + 2000},
        {"fold": f1.index, "symbol": "BTCUSDT", "net_pnl": 6.0, "gross_pnl": 7.0,
         "fees": 1.0, "funding": 0.0, "win": True, "r_net": 0.1, "exit_ts_ms": f1.test_start_ms + 1000},
    ]
    out = monthly_slice_metrics(rounds, folds, initial_equity=1000.0)
    s0 = out["slices"][f0.index]
    assert s0["slice_month"] == f0.label.split("..")[0]
    assert s0["trades"] == 2 and s0["win_rate"] == pytest.approx(0.5)
    assert s0["net_pnl"] == pytest.approx(6.0)
    assert s0["max_drawdown"] == pytest.approx(4.0)
    assert out["summary"]["active_months"] == 2
    assert out["summary"]["positive_months"] == 2
