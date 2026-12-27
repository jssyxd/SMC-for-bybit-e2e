"""Causal SMC v4 features, evidence gate and candidate signal generation.

Vectorized pandas/numpy port of the causal feature stack in
``SMC_v4/backtest/smc_core.py`` / ``SMC_v4/strategy/smc_live_trader_logparams.py``
and ``SMC_v5 bybit_lab/smc/data.py``.  Every value at bar ``i`` uses bars
``<= i`` only (recursive EMA/ATR, trailing rolling windows).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import E2EConfig, StrategyConfig
from ..types import BAR_MS

__all__ = ["compute_smc_features", "build_candidates"]


def _ema(x: np.ndarray, alpha: float) -> np.ndarray:
    """Recursive EMA initialized at the first non-NaN value (causal)."""
    out = np.full(len(x), np.nan, dtype=float)
    val: float | None = None
    for i in range(len(x)):
        v = x[i]
        if np.isnan(v):
            continue
        val = float(v) if val is None else alpha * float(v) + (1.0 - alpha) * val
        out[i] = val
    return out


def compute_smc_features(df: pd.DataFrame, strategy: StrategyConfig) -> pd.DataFrame:
    """Compute causal SMC v4 features/gate for one symbol's 15m bars.

    Required input columns: ``open, high, low, close, volume`` and either
    ``close_ms`` or ``timestamp``.
    """
    n = len(df)
    required = ("open", "high", "low", "close", "volume")
    for c in required:
        if c not in df.columns:
            raise ValueError(f"missing bar column {c!r}")
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    if "timestamp" in df.columns:
        ts = df["timestamp"].to_numpy(dtype=np.int64)
    else:
        ts = df["close_ms"].to_numpy(dtype=np.int64) - BAR_MS
    close_ms = df["close_ms"].to_numpy(dtype=np.int64) if "close_ms" in df.columns else ts + BAR_MS

    ef, es, et = int(strategy.ema_fast), int(strategy.ema_slow), int(strategy.ema_trend)
    af, as_ = int(strategy.atr_fast), int(strategy.atr_slow)
    vs = int(strategy.vol_sma)

    ema_f = _ema(c, 2.0 / (ef + 1.0))
    ema_s = _ema(c, 2.0 / (es + 1.0))
    ema_t = _ema(c, 2.0 / (et + 1.0))

    tr = np.full(n, np.nan, dtype=float)
    if n > 1:
        tr[1:] = np.maximum.reduce([
            h[1:] - l[1:],
            np.abs(h[1:] - c[:-1]),
            np.abs(l[1:] - c[:-1]),
        ])
    atr_f = _ema(tr, 1.0 / af)
    atr_s = _ema(tr, 1.0 / as_)

    vol_sma = pd.Series(v, dtype=float).rolling(vs, min_periods=vs).mean().to_numpy()
    vol_ratio = v / (vol_sma + 1e-9)
    body = np.abs(c - o)
    rng = np.maximum(h - l, 1e-9)
    clv = ((c - l) - (h - c)) / rng
    body_ratio = body / rng
    is_bull = c > o
    is_bear = c < o
    atr_ratio = atr_f / (atr_s + 1e-9)

    vol_spike = vol_ratio > float(strategy.vol_spike)
    trend_long = (c > ema_f) & (ema_f > ema_s) & (c > ema_t)
    trend_short = (c < ema_f) & (ema_f < ema_s) & (c < ema_t)
    vol_long = vol_spike & is_bull & (body > float(strategy.body_ratio_min) * rng)
    vol_short = vol_spike & is_bear & (body > float(strategy.body_ratio_min) * rng)
    atr_ok = (atr_ratio >= float(strategy.atr_ratio_min)) & (atr_ratio <= float(strategy.atr_ratio_max))
    pull_long = is_bull & (np.abs(l - ema_f) / (atr_f + 1e-9) < float(strategy.pullback_mult))
    pull_short = is_bear & (np.abs(h - ema_f) / (atr_f + 1e-9) < float(strategy.pullback_mult))

    score_long = (
        30.0 * trend_long
        + 25.0 * vol_long
        + 15.0 * (clv > float(strategy.clv_threshold))
        + 15.0 * atr_ok
        + 15.0 * pull_long
    )
    score_short = (
        30.0 * trend_short
        + 25.0 * vol_short
        + 15.0 * (clv < -float(strategy.clv_threshold))
        + 15.0 * atr_ok
        + 15.0 * pull_short
    )

    bull_ev = score_long / 10.0
    bear_ev = score_short / 10.0
    s_total = (bull_ev + 1.0) + (bear_ev + 1.0) + 2.0
    b_bull = bull_ev / s_total
    b_bear = bear_ev / s_total
    u = 3.0 / s_total
    tot = bull_ev + bear_ev
    C = np.where(tot > 1e-6, 2.0 * np.minimum(bull_ev, bear_ev) / np.maximum(tot, 1e-9), 0.0)
    gate_passed = (
        (u <= float(strategy.u_max))
        & (C < float(strategy.c_max))
        & (np.maximum(b_bull, b_bear) >= float(strategy.max_belief_min))
    )
    # SMC_v4 live/core parity: len(closes) >= max(atr_slow, ema_slow, vol_sma) + 5
    # after appending bar i (0-based) => i + 1 >= max + 5 => i >= max + 4.
    ready = np.arange(n) >= (max(as_, es, vs) + 4)

    out = pd.DataFrame({
        "timestamp": ts,
        "close_ms": close_ms,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": v,
        "quote_volume": df["quote_volume"].to_numpy(dtype=float) if "quote_volume" in df.columns else c * v,
        "ema_fast": ema_f,
        "ema_slow": ema_s,
        "ema_trend": ema_t,
        "atr_fast": atr_f,
        "atr_slow": atr_s,
        "atr_ratio": atr_ratio,
        "vol_sma": vol_sma,
        "vol_ratio": vol_ratio,
        "clv": clv,
        "body_ratio": body_ratio,
        "score_long": score_long,
        "score_short": score_short,
        "u": u,
        "C": C,
        "b_bull": b_bull,
        "b_bear": b_bear,
        "ready": ready,
        "gate_passed": gate_passed,
    })
    return out


_CANDIDATE_COLS = [
    "symbol", "bar_idx", "ts_ms", "direction", "score", "close", "atr", "sl_dist",
    "u", "c", "score_long", "score_short", "gate_passed",
]


def build_candidates(
    features_by_symbol: dict[str, pd.DataFrame],
    cfg: E2EConfig,
    apply_gate: bool | None = None,
) -> pd.DataFrame:
    """Extract SMC entry candidates (ready & score threshold).

    When ``cfg.gate_tuning.enabled`` the candidate pool is widened to the
    envelope ``u <= max(grid, default_u)`` and ``C < max(grid, default_c)``
    (with ``max_belief >= max_belief_min``) so each fold can select its own
    non-frozen ``u_max/c_max`` from training data.  ``apply_gate=True`` (or
    tuning disabled) retains the legacy pre-filter by the configured defaults.
    The returned ``gate_passed`` column records whether a row passes the
    configured defaults (informational in tuning mode).
    """
    tuning = bool(cfg.gate_tuning.enabled)
    if apply_gate is None:
        apply_gate = not tuning
    if tuning:
        env_u = max(max(cfg.gate_tuning.u_max_grid), float(cfg.strategy.u_max))
        env_c = max(max(cfg.gate_tuning.c_max_grid), float(cfg.strategy.c_max))
    else:
        env_u = float(cfg.strategy.u_max)
        env_c = float(cfg.strategy.c_max)
    rows: list[dict] = []
    for sym in cfg.universe.symbols:
        f = features_by_symbol.get(sym)
        if f is None or len(f) == 0:
            continue
        sl = f["score_long"].to_numpy(dtype=float)
        ss = f["score_short"].to_numpy(dtype=float)
        min_score = cfg.strategy.min_score_for(sym)
        ready = f["ready"].to_numpy(dtype=bool)
        # respect the configured warm-up floor so long-lookback features are defined
        warmup = int(getattr(cfg.data, "warmup_bars", 0) or 0)
        if warmup > 0:
            ready = ready & (np.arange(len(f)) >= warmup)
        close = f["close"].to_numpy(dtype=float)
        atr = f["atr_fast"].to_numpy(dtype=float)
        ts = f["close_ms"].to_numpy(dtype=np.int64)
        u = f["u"].to_numpy(dtype=float)
        cval = f["C"].to_numpy(dtype=float)
        bb = f["b_bull"].to_numpy(dtype=float)
        be = f["b_bear"].to_numpy(dtype=float)
        belief_ok = np.maximum(bb, be) >= float(cfg.strategy.max_belief_min)
        envelope = (u <= env_u) & (cval < env_c) & belief_ok
        default_gate = (u <= float(cfg.strategy.u_max)) & (cval < float(cfg.strategy.c_max)) & belief_ok
        allowed = ready & envelope
        if apply_gate:
            allowed = allowed & default_gate
        long_ok = allowed & (sl >= min_score) & (sl > ss)
        short_ok = allowed & (ss >= min_score) & (ss > sl)
        idx = np.flatnonzero(long_ok | short_ok)
        if len(idx) == 0:
            continue
        for i in idx:
            direction = 1 if long_ok[i] else -1
            atr_i = float(atr[i])
            close_i = float(close[i])
            sl_dist = max(float(cfg.strategy.sl_atr_mult) * atr_i,
                          float(cfg.strategy.sl_floor_pct) * close_i)
            rows.append({
                "symbol": sym,
                "bar_idx": int(i),
                "ts_ms": int(ts[i]),
                "direction": int(direction),
                "score": float(sl[i] if direction == 1 else ss[i]),
                "close": close_i,
                "atr": atr_i,
                "sl_dist": float(sl_dist),
                "u": float(u[i]),
                "c": float(cval[i]),
                "score_long": float(sl[i]),
                "score_short": float(ss[i]),
                "gate_passed": bool(default_gate[i]),
            })
    if not rows:
        return pd.DataFrame(columns=_CANDIDATE_COLS)
    out = pd.DataFrame(rows)
    out = out.sort_values(["ts_ms", "symbol"]).reset_index(drop=True)
    return out[_CANDIDATE_COLS]
