"""Causal feature panel for the SMC v4 Bybit E2E model.

Strictly causal: every feature at bar ``t`` (decision time = 15m bar close)
uses only 15m bars with ``close_ms <= t``, higher-timeframe bars whose own
``close_ms <= t`` (as-of backward merge), funding settlements with
``ts_event <= t`` (as-of backward merge), and cross-sectional values computed
at the same timestamp ``t``.
"""
from __future__ import annotations

from typing import Iterable

import numpy as np
import pandas as pd

from ..config import E2EConfig
from ..data.bybit import load_bars
from ..types import BAR_MS, DAY_MS, TF_MS
from .smc import compute_smc_features

__all__ = [
    "SMC_MODEL_FEATURES",
    "EXTRA_FEATURES",
    "FUNDING_FEATURES",
    "XS_FEATURES",
    "CANDIDATE_FEATURES",
    "FEATURE_NAMES",
    "feature_names_for",
    "build_panel",
    "build_candidate_matrix",
    "panel_manifest",
]

SMC_MODEL_FEATURES = (
    "score_long", "score_short", "score_diff", "score_max",
    "u", "C", "b_bull", "b_bear",
    "vol_ratio", "clv", "body_ratio", "atr_ratio", "atr_pct",
    "ema_dist_fast", "ema_dist_slow", "ema_dist_trend",
)
EXTRA_FEATURES = (
    "ret_1", "ret_4", "ret_16", "ret_96",
    "rvol_4", "rvol_16", "rvol_96",
    "range_atr", "body_atr", "wick_up", "wick_dn",
    "vol_z", "quote_vol_ratio", "rsi14", "macd_hist", "bb_pos20",
    "close_vs_high20", "close_vs_low20",
    "tod_sin", "tod_cos", "dow_sin", "dow_cos",
)
FUNDING_FEATURES = ("funding_rate_latest", "funding_rate_mean_24h")
XS_FEATURES = (
    "xs_ret_16_rel", "xs_ret_16_btc_rel", "xs_vol_ratio_rel",
    "xs_atr_ratio_rel", "xs_score_rank", "market_ret_16", "market_vol_ratio",
)
CANDIDATE_FEATURES = (
    "direction", "direction_short", "score_norm",
    # Direction-aligned funding: positive when the candidate trade is paid to
    # hold the funding flow (short when funding > 0, long when funding < 0).
    "dir_funding_rate_latest", "dir_funding_rate_mean_24h",
)


def htf_feature_names(tf: str) -> tuple[str, ...]:
    return (
        f"htf_{tf}_trend",
        f"htf_{tf}_ema_dist",
        f"htf_{tf}_ret_4",
        f"htf_{tf}_atr_pct",
    )


def feature_names_for(cfg: E2EConfig) -> tuple[str, ...]:
    names: list[str] = []
    names.extend(SMC_MODEL_FEATURES)
    names.extend(EXTRA_FEATURES)
    names.extend(FUNDING_FEATURES)
    for tf in cfg.universe.higher_timeframes:
        names.extend(htf_feature_names(tf))
    names.extend(XS_FEATURES)
    names.extend(CANDIDATE_FEATURES)
    return tuple(names)


FEATURE_NAMES: tuple[str, ...] = ()


def _ema_np(x: np.ndarray, alpha: float) -> np.ndarray:
    out = np.full(len(x), np.nan, dtype=float)
    val: float | None = None
    for i in range(len(x)):
        v = x[i]
        if np.isnan(v):
            continue
        val = float(v) if val is None else alpha * float(v) + (1.0 - alpha) * val
        out[i] = val
    return out


def _extra_features(df: pd.DataFrame) -> pd.DataFrame:
    """Scale-free, strictly causal features derived from 15m OHLCV."""
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    qv = df["quote_volume"].to_numpy(dtype=float) if "quote_volume" in df.columns else c * v
    atr = df["atr_fast"].to_numpy(dtype=float)
    close_ms = df["close_ms"].to_numpy(dtype=np.int64)

    cs = pd.Series(c, dtype=float)
    logc = np.log(np.maximum(c, 1e-12))
    ret_1 = pd.Series(logc).diff(1).to_numpy()
    out: dict[str, np.ndarray] = {}
    for w in (1, 4, 16, 96):
        out[f"ret_{w}"] = ret_1 if w == 1 else pd.Series(logc).diff(w).to_numpy()
    r1 = pd.Series(ret_1, dtype=float)
    for w in (4, 16, 96):
        out[f"rvol_{w}"] = r1.rolling(w, min_periods=w).std(ddof=0).to_numpy()

    out["range_atr"] = (h - l) / (atr + 1e-9)
    out["body_atr"] = np.abs(c - o) / (atr + 1e-9)
    out["wick_up"] = (h - np.maximum(o, c)) / (atr + 1e-9)
    out["wick_dn"] = (np.minimum(o, c) - l) / (atr + 1e-9)

    vs = pd.Series(v, dtype=float)
    vmean = vs.rolling(20, min_periods=20).mean()
    vstd = vs.rolling(20, min_periods=20).std(ddof=0)
    out["vol_z"] = ((vs - vmean) / (vstd + 1e-9)).to_numpy()
    qvs = pd.Series(qv, dtype=float)
    out["quote_vol_ratio"] = (qvs / (qvs.rolling(20, min_periods=20).mean() + 1e-9)).to_numpy()

    # RSI(14), Wilder alpha=1/14 (causal)
    delta = cs.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    ag = gain.ewm(alpha=1.0 / 14.0, adjust=False, ignore_na=True).mean()
    al = loss.ewm(alpha=1.0 / 14.0, adjust=False, ignore_na=True).mean()
    rs = ag / (al + 1e-12)
    out["rsi14"] = (100.0 - 100.0 / (1.0 + rs)).to_numpy()

    e12 = cs.ewm(span=12, adjust=False).mean()
    e26 = cs.ewm(span=26, adjust=False).mean()
    macd = e12 - e26
    sig = macd.ewm(span=9, adjust=False).mean()
    out["macd_hist"] = (macd - sig).to_numpy() / (c + 1e-9)

    sma20 = cs.rolling(20, min_periods=20).mean()
    std20 = cs.rolling(20, min_periods=20).std(ddof=0)
    out["bb_pos20"] = ((cs - sma20) / (2.0 * std20 + 1e-9)).to_numpy()
    h20 = pd.Series(h, dtype=float).rolling(20, min_periods=20).max()
    l20 = pd.Series(l, dtype=float).rolling(20, min_periods=20).min()
    out["close_vs_high20"] = (cs / (h20 + 1e-9) - 1.0).to_numpy()
    out["close_vs_low20"] = (cs / (l20 + 1e-9) - 1.0).to_numpy()

    # cyclical time features from the decision timestamp (close_ms)
    tod = (close_ms % DAY_MS) / float(DAY_MS)
    dow = pd.to_datetime(close_ms, unit="ms", utc=True).dayofweek.to_numpy(dtype=float)
    out["tod_sin"] = np.sin(2.0 * np.pi * tod)
    out["tod_cos"] = np.cos(2.0 * np.pi * tod)
    out["dow_sin"] = np.sin(2.0 * np.pi * dow / 7.0)
    out["dow_cos"] = np.cos(2.0 * np.pi * dow / 7.0)
    return pd.DataFrame(out)


def _higher_tf_features(
    symbol: str, tf: str, cfg: E2EConfig, bars: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Causal higher-timeframe features keyed by htf ``close_ms``."""
    b = bars if bars is not None else load_bars(symbol, tf, cfg.data.root, validate=cfg.data.validate)
    c = b["close"].to_numpy(dtype=float)
    h = b["high"].to_numpy(dtype=float)
    l = b["low"].to_numpy(dtype=float)
    ema20 = _ema_np(c, 2.0 / 21.0)
    ema50 = _ema_np(c, 2.0 / 51.0)
    tr = np.full(len(c), np.nan)
    if len(c) > 1:
        tr[1:] = np.maximum.reduce([h[1:] - l[1:], np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])])
    atr14 = _ema_np(tr, 1.0 / 14.0)
    out = pd.DataFrame({
        "htf_close_ms": b["close_ms"].to_numpy(dtype=np.int64),
        f"htf_{tf}_trend": c / (ema50 + 1e-9) - 1.0,
        f"htf_{tf}_ema_dist": c / (ema20 + 1e-9) - 1.0,
        f"htf_{tf}_ret_4": pd.Series(c).pct_change(4).to_numpy(),
        f"htf_{tf}_atr_pct": atr14 / (c + 1e-9),
    })
    return out.dropna(subset=["htf_close_ms"]).reset_index(drop=True)


def _funding_features(funding: pd.DataFrame | None, close_ms: np.ndarray) -> pd.DataFrame:
    if funding is None or len(funding) == 0:
        return pd.DataFrame({
            "close_ms": close_ms,
            "funding_rate_latest": np.zeros(len(close_ms)),
            "funding_rate_mean_24h": np.zeros(len(close_ms)),
        })
    f = funding[["ts_event", "funding_rate"]].sort_values("ts_event").reset_index(drop=True)
    f["funding_rate"] = f["funding_rate"].astype(float)
    f["funding_rate_mean_24h"] = f["funding_rate"].rolling(3, min_periods=1).mean()
    left = pd.DataFrame({"close_ms": close_ms})
    merged = pd.merge_asof(
        left.sort_values("close_ms"),
        f.rename(columns={"ts_event": "funding_ts_event", "funding_rate": "funding_rate_latest"}),
        left_on="close_ms",
        right_on="funding_ts_event",
        direction="backward",
    )
    merged = merged.sort_values("close_ms").reset_index(drop=True)
    merged["funding_rate_latest"] = merged["funding_rate_latest"].fillna(0.0)
    merged["funding_rate_mean_24h"] = merged["funding_rate_mean_24h"].fillna(0.0)
    return merged[["close_ms", "funding_rate_latest", "funding_rate_mean_24h"]]


def build_panel(
    bars_by_symbol: dict[str, pd.DataFrame],
    funding_by_symbol: dict[str, pd.DataFrame] | None,
    cfg: E2EConfig,
    htf_bars_by_symbol: dict[str, dict[str, pd.DataFrame]] | None = None,
) -> dict[str, pd.DataFrame]:
    """Build the causal per-symbol feature panel with HTF, funding and XS features.

    ``htf_bars_by_symbol`` allows callers (live/online feature refresh) to pass
    in-memory higher-timeframe bars keyed by ``{symbol: {timeframe: bars}}``;
    when omitted the governed lake parquet files are loaded as before.
    """
    funding_by_symbol = funding_by_symbol or {}
    htf_bars_by_symbol = htf_bars_by_symbol or {}
    panels: dict[str, pd.DataFrame] = {}
    for sym in cfg.universe.symbols:
        bars = bars_by_symbol.get(sym)
        if bars is None or len(bars) == 0:
            continue
        if {"atr_fast", "ema_fast", "gate_passed"} <= set(bars.columns):
            # precomputed compute_smc_features() output: do not recompute
            smc = bars.reset_index(drop=True).copy()
        else:
            smc = compute_smc_features(bars, cfg.strategy)
        extra = _extra_features(smc)
        df = pd.concat([smc.reset_index(drop=True), extra.reset_index(drop=True)], axis=1)

        # SMC model-side derived columns
        atr_fast = df["atr_fast"].to_numpy(dtype=float)
        close = df["close"].to_numpy(dtype=float)
        df["score_diff"] = df["score_long"] - df["score_short"]
        df["score_max"] = np.maximum(df["score_long"], df["score_short"])
        df["atr_pct"] = atr_fast / (close + 1e-9)
        df["ema_dist_fast"] = close / (df["ema_fast"].to_numpy(dtype=float) + 1e-9) - 1.0
        df["ema_dist_slow"] = close / (df["ema_slow"].to_numpy(dtype=float) + 1e-9) - 1.0
        df["ema_dist_trend"] = close / (df["ema_trend"].to_numpy(dtype=float) + 1e-9) - 1.0

        # funding as-of merge
        fdf = _funding_features(funding_by_symbol.get(sym), df["close_ms"].to_numpy(dtype=np.int64))
        df = pd.merge_asof(
            df.sort_values("close_ms").reset_index(drop=True),
            fdf.sort_values("close_ms").reset_index(drop=True),
            on="close_ms",
            direction="backward",
        )

        # higher-timeframe features as-of merge on htf close_ms <= 15m close_ms
        for tf in cfg.universe.higher_timeframes:
            htf_in = (htf_bars_by_symbol.get(sym) or {}).get(tf)
            htf = _higher_tf_features(sym, tf, cfg, bars=htf_in)
            df = pd.merge_asof(
                df.sort_values("close_ms").reset_index(drop=True),
                htf,
                left_on="close_ms",
                right_on="htf_close_ms",
                direction="backward",
            )
            df = df.drop(columns=["htf_close_ms"], errors="ignore")

        panels[sym] = df.sort_values("close_ms").reset_index(drop=True)

    # ---- cross-sectional features across configured symbols at the same t ----
    if panels:
        symbols = list(panels)
        # align by close_ms via concat on indexed frames
        def _col(sym: str, name: str) -> pd.Series:
            p = panels[sym]
            return pd.Series(p[name].to_numpy(dtype=float), index=p["close_ms"].to_numpy(dtype=np.int64))

        cols = ["ret_16", "vol_ratio", "atr_ratio", "score_max"]
        frames = {s: pd.DataFrame({c: _col(s, c) for c in cols}) for s in symbols}
        ret16 = pd.concat({s: frames[s]["ret_16"] for s in symbols}, axis=1)
        volr = pd.concat({s: frames[s]["vol_ratio"] for s in symbols}, axis=1)
        atrr = pd.concat({s: frames[s]["atr_ratio"] for s in symbols}, axis=1)
        smax = pd.concat({s: frames[s]["score_max"] for s in symbols}, axis=1)
        mean_ret = ret16.mean(axis=1)
        mean_vol = volr.mean(axis=1)
        mean_atr = atrr.mean(axis=1)
        btc_ref = ret16["BTCUSDT"] if "BTCUSDT" in ret16.columns else mean_ret
        rank = smax.rank(axis=1, pct=True)

        for sym in symbols:
            p = panels[sym]
            idx = p["close_ms"].to_numpy(dtype=np.int64)
            p["xs_ret_16_rel"] = (ret16[sym].reindex(idx).to_numpy() - mean_ret.reindex(idx).to_numpy())
            p["xs_ret_16_btc_rel"] = (ret16[sym].reindex(idx).to_numpy() - btc_ref.reindex(idx).to_numpy())
            p["xs_vol_ratio_rel"] = (volr[sym].reindex(idx).to_numpy() - mean_vol.reindex(idx).to_numpy())
            p["xs_atr_ratio_rel"] = (atrr[sym].reindex(idx).to_numpy() - mean_atr.reindex(idx).to_numpy())
            p["xs_score_rank"] = rank[sym].reindex(idx).to_numpy()
            p["market_ret_16"] = mean_ret.reindex(idx).to_numpy()
            p["market_vol_ratio"] = mean_vol.reindex(idx).to_numpy()
            panels[sym] = p.sort_values("close_ms").reset_index(drop=True)
    return panels


def build_candidate_matrix(
    panel: dict[str, pd.DataFrame],
    candidates: pd.DataFrame,
    cfg: E2EConfig,
) -> tuple[pd.DataFrame, list[str]]:
    """Join candidate rows to causal panel features -> model matrix."""
    fnames = list(feature_names_for(cfg))
    if candidates is None or len(candidates) == 0:
        empty = pd.DataFrame(columns=list(candidates.columns if candidates is not None else []) + fnames)
        return empty, fnames
    parts: list[pd.DataFrame] = []
    for sym in cfg.universe.symbols:
        sub = candidates[candidates["symbol"] == sym].copy()
        if len(sub) == 0:
            continue
        p = panel.get(sym)
        if p is None or len(p) == 0:
            raise ValueError(f"missing panel for {sym}")
        cols = ["close_ms"] + [c for c in fnames if c in p.columns and c not in sub.columns]
        merged = sub.merge(
            p[cols].drop_duplicates("close_ms"),
            left_on="ts_ms",
            right_on="close_ms",
            how="left",
            sort=False,
        )
        parts.append(merged)
    if not parts:
        out = candidates.copy()
    else:
        out = pd.concat(parts, ignore_index=True)
        if "ts_ms" in out.columns and "symbol" in out.columns:
            out = out.sort_values(["ts_ms", "symbol"]).reset_index(drop=True)
    # candidate-side derived features
    dir_v = out["direction"].to_numpy(dtype=float)
    out["direction_short"] = (dir_v < 0).astype(float)
    out["score_norm"] = out["score"].to_numpy(dtype=float) / 100.0
    for src in ("funding_rate_latest", "funding_rate_mean_24h"):
        vals = out[src].to_numpy(dtype=float) if src in out.columns else np.zeros(len(out), dtype=float)
        out[f"dir_{src}"] = dir_v * vals
    for c in fnames:
        if c not in out.columns:
            out[c] = 0.0
    # record whether every feature was finite before filling warm-up gaps with 0
    finite_mask = np.ones(len(out), dtype=bool)
    for c in fnames:
        col = pd.to_numeric(out[c], errors="coerce").replace([np.inf, -np.inf], np.nan)
        finite_mask &= col.notna().to_numpy()
        out[c] = col.fillna(0.0).astype(float)
    out["features_complete"] = finite_mask
    return out, fnames


def panel_manifest(panel: dict[str, pd.DataFrame], cfg: E2EConfig, config_hash: str = "") -> dict:
    """Small manifest describing the built panel (sizes, ranges, feature schema)."""
    syms = {}
    for sym, df in panel.items():
        syms[sym] = {
            "rows": int(len(df)),
            "first_close_ms": int(df["close_ms"].iloc[0]) if len(df) else None,
            "last_close_ms": int(df["close_ms"].iloc[-1]) if len(df) else None,
        }
    return {
        "symbols": syms,
        "feature_names": list(feature_names_for(cfg)),
        "n_features": len(feature_names_for(cfg)),
        "config_hash": config_hash,
    }


FEATURE_NAMES = feature_names_for(E2EConfig())
