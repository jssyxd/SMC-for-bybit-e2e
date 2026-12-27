"""Factor evaluation (IC / RankIC / IC-IR) for the tutorial's factor stage.

Forward return: ``close[t + horizon] / close[t] - 1``.  IC is computed
per symbol as the time-series Pearson correlation between the causal feature
and the forward return over rows where the feature is valid; the report
aggregates across the three symbols.  This is an evaluation diagnostic only —
it is never used inside features or model training.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import E2EConfig
from .panel import FEATURE_NAMES, feature_names_for

__all__ = ["compute_factor_ic"]


def _pearson(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3:
        return float("nan")
    xm = x - x.mean()
    ym = y - y.mean()
    den = float(np.sqrt((xm * xm).sum() * (ym * ym).sum()))
    if den <= 1e-15:
        return float("nan")
    return float((xm * ym).sum() / den)


def _spearman(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3:
        return float("nan")
    rx = pd.Series(x).rank(method="average").to_numpy(dtype=float)
    ry = pd.Series(y).rank(method="average").to_numpy(dtype=float)
    return _pearson(rx, ry)


def compute_factor_ic(
    panel_by_symbol: dict[str, pd.DataFrame],
    feature_names: list[str] | tuple[str, ...] | None = None,
    horizon_bars: int = 16,
    cfg: E2EConfig | None = None,
) -> pd.DataFrame:
    """Evaluate factor IC/RankIC across symbols at a fixed forward horizon."""
    fnames = list(feature_names) if feature_names is not None else list(FEATURE_NAMES)
    if cfg is not None and feature_names is None:
        fnames = list(feature_names_for(cfg))
    h = int(horizon_bars)
    if h <= 0:
        raise ValueError("horizon_bars must be > 0")
    per_symbol: dict[str, list[dict]] = {f: [] for f in fnames}
    n_obs: dict[str, int] = {f: 0 for f in fnames}
    for sym, df in panel_by_symbol.items():
        if df is None or len(df) <= h + 2:
            continue
        close = df["close"].to_numpy(dtype=float)
        fwd = np.full(len(df), np.nan, dtype=float)
        fwd[:-h] = close[h:] / np.maximum(close[:-h], 1e-12) - 1.0
        for f in fnames:
            if f not in df.columns:
                continue
            x = df[f].to_numpy(dtype=float)
            mask = np.isfinite(x) & np.isfinite(fwd)
            if mask.sum() < 30:
                continue
            xv = x[mask]
            yv = fwd[mask]
            ic = _pearson(xv, yv)
            ric = _spearman(xv, yv)
            if np.isfinite(ic):
                per_symbol[f].append({"symbol": sym, "ic": ic, "rank_ic": ric})
                n_obs[f] += int(mask.sum())
    rows = []
    for f in fnames:
        vals = per_symbol.get(f, [])
        if not vals:
            rows.append({
                "factor": f, "n_obs": 0, "ic_mean": 0.0, "rank_ic_mean": 0.0,
                "ic_std": 0.0, "ic_ir": 0.0, "positive_ratio": 0.0, "t_stat": 0.0,
            })
            continue
        ics = np.array([v["ic"] for v in vals], dtype=float)
        rics = np.array([v["rank_ic"] for v in vals], dtype=float)
        ic_mean = float(ics.mean())
        ric_mean = float(rics.mean())
        ic_std = float(ics.std(ddof=1)) if len(ics) > 1 else 0.0
        ic_ir = ic_mean / (ic_std + 1e-12) if len(ics) > 1 else 0.0
        n = n_obs[f]
        denom = max(1e-12, 1.0 - ic_mean * ic_mean)
        t_stat = float(ic_mean * np.sqrt(max(n - 2, 0) / denom)) if n > 2 else 0.0
        rows.append({
            "factor": f,
            "n_obs": int(n),
            "ic_mean": ic_mean,
            "rank_ic_mean": ric_mean,
            "ic_std": ic_std,
            "ic_ir": float(ic_ir),
            "positive_ratio": float((ics > 0).mean()),
            "t_stat": t_stat,
        })
    out = pd.DataFrame(rows)
    if len(out):
        out["_abs"] = out["ic_mean"].abs()
        out = out.sort_values(["_abs", "factor"], ascending=[False, True]).drop(columns=["_abs"])
    return out.reset_index(drop=True)
