"""Per-fold selection of the non-frozen Dirichlet gate parameters u_max/c_max.

The gate thresholds are no longer frozen to a baseline id.  For each
walk-forward fold they are re-selected from the fold's **training** window
(matured, filled, valid, cost-covered candidates) by grid search over
``GateTuningConfig.u_max_grid x c_max_grid``.  The test window is never used.

Selection objective:
  * ``net_lcb``       = mean(net_r) - z * std(net_r) / sqrt(n)
  * ``net_expectancy`` = mean(net_r)
subject to ``n >= min_trades``.  When no grid point is eligible, the
configured defaults ``strategy.u_max / strategy.c_max`` are kept and the
reason is recorded (fail-closed provenance, never silently optimising on OOS).
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .config import E2EConfig

__all__ = ["gate_mask", "select_gate_params"]


def gate_mask(df: pd.DataFrame, u_max: float, c_max: float) -> np.ndarray:
    """Boolean mask for ``u <= u_max and C < c_max`` (max_belief is pre-filtered)."""
    if df is None or len(df) == 0:
        return np.zeros(0, dtype=bool)
    u = df["u"].to_numpy(dtype=float)
    c = df["c"].to_numpy(dtype=float)
    return (np.isfinite(u) & np.isfinite(c) & (u <= float(u_max)) & (c < float(c_max)))


def _stats(net_r: np.ndarray, win: np.ndarray) -> dict[str, float]:
    n = int(len(net_r))
    if n == 0:
        return {"trades": 0, "net_expectancy": 0.0, "net_lcb": 0.0, "net_r_sum": 0.0,
                "win_rate": 0.0, "net_r_std": 0.0}
    mean = float(net_r.mean())
    std = float(net_r.std(ddof=1)) if n > 1 else 0.0
    return {
        "trades": n,
        "net_expectancy": mean,
        "net_r_sum": float(net_r.sum()),
        "win_rate": float(win.mean()),
        "net_r_std": std,
    }


def select_gate_params(
    select_df: pd.DataFrame,
    cfg: E2EConfig,
    *,
    fold_index: int | None = None,
) -> dict[str, Any]:
    """Select ``(u_max, c_max)`` from a training/validation candidate dataframe.

    ``select_df`` must already be limited to the fold's selection window and to
    matured, filled, valid, feature-complete, funding-complete labels.  It may
    contain the full gate-envelope candidate pool; rows outside the grid are
    ignored per grid point.
    """
    gt = cfg.gate_tuning
    defaults = {"u_max": float(cfg.strategy.u_max), "c_max": float(cfg.strategy.c_max)}
    if select_df is None or len(select_df) == 0:
        return {
            "fold": fold_index,
            "u_max": defaults["u_max"],
            "c_max": defaults["c_max"],
            "reason": "no_selection_rows",
            "trades": 0,
            "objective": None,
            "grid_rows": [],
            "selection_split": gt.selection_split,
        }
    net_r = select_df["net_r"].to_numpy(dtype=float)
    win = select_df["win"].to_numpy(dtype=float)
    valid_rows = np.isfinite(net_r)
    if not valid_rows.any():
        return {
            "fold": fold_index,
            "u_max": defaults["u_max"],
            "c_max": defaults["c_max"],
            "reason": "no_finite_labels",
            "trades": 0,
            "objective": None,
            "grid_rows": [],
            "selection_split": gt.selection_split,
        }
    grid_rows: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    for u_max in gt.u_max_grid:
        for c_max in gt.c_max_grid:
            mask = gate_mask(select_df, float(u_max), float(c_max)) & valid_rows
            sub_r = net_r[mask]
            sub_w = win[mask]
            st = _stats(sub_r, sub_w)
            lcb = st["net_expectancy"] - float(gt.lcb_z) * (
                st["net_r_std"] / np.sqrt(max(st["trades"], 1))
            )
            row = {
                "fold": fold_index,
                "u_max": float(u_max),
                "c_max": float(c_max),
                "trades": int(st["trades"]),
                "net_expectancy": float(st["net_expectancy"]),
                "net_r_sum": float(st["net_r_sum"]),
                "net_r_std": float(st["net_r_std"]),
                "net_lcb": float(lcb),
                "win_rate": float(st["win_rate"]),
                "eligible": bool(st["trades"] >= int(gt.min_trades)),
            }
            grid_rows.append(row)
            if row["eligible"]:
                eligible.append(row)
    if not eligible:
        return {
            "fold": fold_index,
            "u_max": defaults["u_max"],
            "c_max": defaults["c_max"],
            "reason": f"insufficient_trades(min={int(gt.min_trades)})",
            "trades": 0,
            "objective": None,
            "grid_rows": grid_rows,
            "selection_split": gt.selection_split,
        }
    metric_key = "net_lcb" if gt.objective == "net_lcb" else "net_expectancy"
    # highest objective; ties prefer the more conservative gate (lower u_max, c_max)
    best = max(
        eligible,
        key=lambda r: (r[metric_key], -r["u_max"], -r["c_max"], r["trades"]),
    )
    return {
        "fold": fold_index,
        "u_max": float(best["u_max"]),
        "c_max": float(best["c_max"]),
        "reason": "selected",
        "trades": int(best["trades"]),
        "net_expectancy": float(best["net_expectancy"]),
        "net_lcb": float(best["net_lcb"]),
        "win_rate": float(best["win_rate"]),
        "objective": float(best[metric_key]),
        "grid_rows": grid_rows,
        "selection_split": gt.selection_split,
    }
