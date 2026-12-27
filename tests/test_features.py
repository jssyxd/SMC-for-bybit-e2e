"""Causal SMC/panel feature tests: formulas, ready threshold and future-mutation invariance."""
from __future__ import annotations

import numpy as np
import pandas as pd

from smc_e2e.config import DataConfig, default_config, replace
from smc_e2e.data.bybit import load_bars, load_funding
from smc_e2e.features.factor_eval import compute_factor_ic
from smc_e2e.features.panel import (
    build_candidate_matrix,
    build_panel,
    feature_names_for,
)
from smc_e2e.features.smc import build_candidates, compute_smc_features
from smc_e2e.types import BAR_MS, HOUR_MS
from tests.conftest import make_bars, make_funding, write_lake


def test_smc_formulas_and_ready_parity():
    bars = make_bars(400, seed=3)
    cfg = default_config()
    f = compute_smc_features(bars, cfg.strategy)
    # ready = first index i with len(closes)=i+1 >= max(atr_slow=50, ema_slow=50, vol_sma=20)+5 = 55
    assert int(np.argmax(f["ready"].to_numpy())) == 54
    # evidence math: u = 3 / ((sl/10+1)+(ss/10+1)+2); C = 2*min / (sum)
    sl = f["score_long"].to_numpy()
    ss = f["score_short"].to_numpy()
    bull = sl / 10.0
    bear = ss / 10.0
    S = (bull + 1.0) + (bear + 1.0) + 2.0
    assert np.allclose(f["u"].to_numpy(), 3.0 / S)
    assert np.allclose(f["b_bull"].to_numpy(), bull / S)
    assert np.allclose(f["b_bear"].to_numpy(), bear / S)
    tot = bull + bear
    exp_c = np.where(tot > 1e-6, 2.0 * np.minimum(bull, bear) / np.maximum(tot, 1e-9), 0.0)
    assert np.allclose(f["C"].to_numpy(), exp_c)
    exp_gate = (
        (f["u"].to_numpy() <= cfg.strategy.u_max)
        & (f["C"].to_numpy() < cfg.strategy.c_max)
        & (np.maximum(f["b_bull"], f["b_bear"]).to_numpy() >= cfg.strategy.max_belief_min)
    )
    assert np.array_equal(f["gate_passed"].to_numpy(), exp_gate)
    # scores are multiples of 5 in [0, 100]
    assert np.all((sl % 5 == 0) & (sl >= 0) & (sl <= 100))


def test_smc_features_future_mutation_invariance():
    bars = make_bars(500, seed=5)
    cfg = default_config()
    f0 = compute_smc_features(bars, cfg.strategy)
    probe = 350
    mut = bars.copy()
    mut.loc[probe + 1:, ["open", "high", "low", "close"]] *= 3.0
    mut.loc[probe + 1:, "volume"] *= 50.0
    f1 = compute_smc_features(mut, cfg.strategy)
    cols = [c for c in f0.columns if c not in ("timestamp", "close_ms")]
    a = f0.loc[:probe, cols].to_numpy(dtype=float)
    # ready/gate are bool; compare numerically
    b = f1.loc[:probe, cols].to_numpy(dtype=float)
    assert np.allclose(a, b, equal_nan=True)


def test_candidates_and_matrix_sorted_and_finite(synthetic_lake, small_cfg):
    bars_by_sym = {s: load_bars(s, "15m", small_cfg.data.root) for s in small_cfg.universe.symbols}
    funding = {s: load_funding(s, small_cfg.data.funding_root) for s in small_cfg.universe.symbols}
    smc = {s: compute_smc_features(b, small_cfg.strategy) for s, b in bars_by_sym.items()}
    cands = build_candidates(smc, small_cfg)
    assert set(cands.columns) >= {"symbol", "bar_idx", "ts_ms", "direction", "score", "close", "atr", "sl_dist"}
    assert (cands["bar_idx"] >= small_cfg.data.warmup_bars).all()
    assert set(cands["symbol"]).issubset(set(small_cfg.universe.symbols))
    panel = build_panel(smc, funding, small_cfg)
    # candidate timestamps must align with panel close_ms
    for s in small_cfg.universe.symbols:
        assert panel[s]["close_ms"].is_unique
    mat, fnames = build_candidate_matrix(panel, cands, small_cfg)
    assert list(fnames) == list(feature_names_for(small_cfg))
    if len(mat):
        assert mat["ts_ms"].is_monotonic_increasing
        assert not mat[fnames].isna().any().any()
        assert "features_complete" in mat.columns
        assert mat["features_complete"].dtype == bool
    # factor IC diagnostic table has one row per feature
    ic = compute_factor_ic(panel, list(fnames), horizon_bars=8, cfg=small_cfg)
    assert len(ic) == len(fnames)
    assert {"factor", "n_obs", "ic_mean", "rank_ic_mean", "ic_ir", "t_stat"} <= set(ic.columns)


def test_panel_future_mutation_invariance(tmp_path):
    data_root, fund_root = write_lake(tmp_path, symbols=("BTCUSDT", "ETHUSDT", "BNBUSDT"), n15=700, seed=4)
    cfg = replace(default_config(), data=DataConfig(root=str(data_root), funding_root=str(fund_root), warmup_bars=120))
    syms = list(cfg.universe.symbols)

    def load_all():
        bars = {s: load_bars(s, "15m", data_root) for s in syms}
        fund = {s: load_funding(s, fund_root) for s in syms}
        smc = {s: compute_smc_features(b, cfg.strategy) for s, b in bars.items()}
        panel = build_panel(smc, fund, cfg)
        return bars, fund, panel

    _, _, p0 = load_all()
    probe_close = int(p0["BTCUSDT"]["close_ms"].iloc[500])

    # mutate every future bar/funding/HTF row after probe_close on disk and in memory
    for s in syms:
        p15 = data_root / s / "15m" / f"{s}_15m.parquet"
        df = pd.read_parquet(p15)
        fut = (df["timestamp"] + BAR_MS) > probe_close
        df.loc[fut, ["open", "high", "low", "close"]] *= 2.5
        df.loc[fut, "volume"] *= 10.0
        df.to_parquet(p15, index=False)
        for tf, tf_ms in (("1h", HOUR_MS), ("4h", 4 * HOUR_MS)):
            p = data_root / s / tf / f"{s}_{tf}.parquet"
            d = pd.read_parquet(p)
            f2 = (d["timestamp"] + tf_ms) > probe_close
            d.loc[f2, ["open", "high", "low", "close"]] *= 2.5
            d.to_parquet(p, index=False)
        pf = fund_root / s / f"{s}_funding_rate.parquet"
        fdf = pd.read_parquet(pf)
        fdf.loc[fdf["ts_event"] > probe_close, "funding_rate"] = 0.0099
        fdf.to_parquet(pf, index=False)

    _, _, p1 = load_all()
    for s in syms:
        m = p0[s]["close_ms"].to_numpy() <= probe_close
        cols = [c for c in p0[s].columns if c not in ("timestamp", "close_ms")]
        a = p0[s].loc[m, cols].to_numpy(dtype=float)
        b = p1[s].loc[m, cols].to_numpy(dtype=float)
        assert a.shape == b.shape
        assert np.allclose(a, b, equal_nan=True), f"future mutation leaked into {s} panel at/before probe"


def test_feature_mutation_test_can_fail():
    """Planted-failure control: a deliberately forward-looking feature must be caught."""
    bars = make_bars(300, seed=2)
    cfg = default_config()
    f0 = compute_smc_features(bars, cfg.strategy)
    probe = 200
    mut = bars.copy()
    mut.loc[probe + 1:, "close"] *= 2.0
    f0["leaky"] = f0["close"].shift(-1)
    # a future leak changes at probe when future changes; confirm our real features do not
    leaky0 = f0["leaky"].to_numpy(copy=True)
    f1 = compute_smc_features(mut, cfg.strategy)
    f1["leaky"] = pd.Series(f1["close"]).shift(-1).to_numpy()
    assert leaky0[probe] != f1["leaky"].iloc[probe]
    for col in ("close", "score_long", "score_short", "u", "C"):
        assert f0[col].iloc[probe] == f1[col].iloc[probe]
